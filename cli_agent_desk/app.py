"""Interactive event loop, mouse handling and launcher for desk-agy.

One loop serves three modes:

* ``standalone`` - the full screen; the provider's CLI (``agy`` by default) runs inline with the terminal restored.
* ``left`` - the tmux sidebar; switching conversations goes through ``bridge``,
  which rewrites the shared state file and respawns the centre pane.
* ``right`` - the tmux context monitor, pinned to the conversation in the shared
  state file and locking onto a brand-new conversation when one appears.
* ``center`` - the transcript viewer in the centre slot while no CLI runs: it shows the conversation
  the state file names, and Enter (or ``[Resume]``) swaps its CLI in through ``bridge``.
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
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from subprocess import DEVNULL
from typing import Callable, Protocol

from .active_state import (
    ActiveState,
    default_state_path,
    now_iso,
    read_active_state,
    resolve_new_conversation,
    write_active_state,
)
from .data import (
    ALL_WORKSPACES,
    ContextStats,
    ConversationSummary,
    QuotaInfo,
    TranscriptMessage,
    discover_workspaces,
    existing_dir,
    merge_conversations,
    workspace_label,
)
from .desk import (
    BRAND_ACCENT,
    CONFIG_FILE,
    DEFAULT_ACCENT,
    LAYOUT_BOTTOM,
    LAYOUT_COLUMNS,
    PIN_LIFETIME_RUNNING,
    DeskProfile,
    desk_labels,
    read_provider_filter,
    read_settings,
    resolve_default_provider,
    write_config,
    write_default_provider,
)
from .keys import DOUBLE_CLICK_SECONDS, MOUSE_OFF, MOUSE_ON, VIEW_DELAY_SECONDS, MouseEvent, incomplete_tail, tokenize_keys
from .layout_store import clear_layout, read_layout, with_deltas, write_layout
from .pins import flip_pin, load_pins, pins_path
from .providers import Provider, get_provider
from .providers.base import new_session_id
from .quota_refresh import Job as QuotaJob, notice_for as quota_notice, plan as plan_quota
from .search import BodySearch, Source, find_match
from .tmux_launcher import (
    IDLE_CAP,
    IDLE_TTL_MINUTES,
    Tmux,
    TmuxError,
    apply_saved_tmux_widths,
    auto_exit_due,
    busy_tool_panes,
    kill_workspace,
    shown_sides,
    tool_shown,
    tool_command_line,
    last_input_time,
    open_folder_browser,
    pane_shell_command,
    conv_has_pane,
    current_window_width,
    detach_pane_client,
    read_workspace_meta,
    reclaim_hidden,
    reset_pane_widths,
    running_agent_panes,
    save_current_tmux_widths,
    stamp_centre_pane,
    toggle_pane,
)
from .ui import (
    RESIZE_STEP,
    DropdownEntry,
    ViewState,
    button_homes,
    clamp_selection,
    dropdown_entries,
    hit_test,
    layout_mode,
    render_pane,
    render_screen,
    search_misses,
    selected_item,
    selected_providers,
    target_workspace,
    three_column_widths,
    visible_items,
    workspace_names,
)
from .workspace_store import (
    WorkspacePrefs,
    add_workspace,
    complete_directory,
    hide_workspace,
    normalize_workspace_path,
    read_workspace_prefs,
    remove_workspace,
    unhide_workspace,
    write_workspace_prefs,
)

__all__ = ["App", "build_pane_snapshot", "build_snapshot", "reload_state", "tokenize_keys"]

ENTER_SCREEN = "\x1b[?1049h\x1b[?25l"
LEAVE_SCREEN = "\x1b[?25h\x1b[?1049l"
REFRESH_SECONDS = 60.0
SETTINGS_POPUP_SIZE = ("90%", "90%")  # the settings popup's width and height: a share of the client, so it fits a small one too (tmux refuses a fixed size larger than the client); the F1 help is the same
LIVE_REFRESH_GAP = 1.0  # minimum seconds between event-driven refreshes
NOTICE_SECONDS = 4.0
QUOTA_NOTICE_SECONDS = 3.0  # a quota refresh's result (or why it did not run) stays this long
SEARCH_STOP_SECONDS = 5.0  # longest wait for a body search thread at exit (it stops at the next file)
PENDING_LOAD_SECONDS = 2.0  # how often a Right pane waiting for a new conversation re-reads the database
CENTRE_CHECK_SECONDS = 1.0  # how often the sidebar of a viewer desk checks that the centre pane is still there
AUTO_EXIT_CHECK_SECONDS = 10.0  # how often the Right pane of a desk with Auto exit on checks for it
TRANSCRIPT_CACHE_SIZE = 64
SCROLL_STEP = 5
WHEEL_LINES = 3
QUOTA_NOT_SET_UP = "not set up (see README)"
NEXT_FOCUS = {"list": "center", "center": "right", "right": "list"}
Transcript = tuple[list[TranscriptMessage], ContextStats]
# (transcript file stat key, refresh generation it was loaded in, the transcript)
_CacheEntry = tuple[tuple[int, int] | None, int, Transcript]


class CenterBridge(Protocol):
    """Switches the tmux centre pane to a conversation (or a fresh session when ``item`` is None).

    ``provider`` names the provider of a fresh session; a conversation always uses its own provider.
    ``resume`` starts (or swaps in) the CLI of a conversation the viewer shows. Bridges may also offer
    ``keep_centre`` to restore the viewer after the centre pane has gone; the sidebar calls it when present.
    """

    def switch(self, item: ConversationSummary | None, workspace: str, known_ids: list[str],
               provider: str | None = None) -> None: ...

    def resume(self, item: ConversationSummary, known_ids: list[str]) -> None: ...


def _resolve(provider: Provider | None) -> Provider:
    return get_provider() if provider is None else provider


def _after_command(argv: list[str]) -> list[str]:
    """``argv`` without its leading command; ``App._run_agy`` puts the command back."""
    return argv[1:]


# The loaders below are module-level so tests can patch them; each one delegates to the provider.


def load_conversations(limit: int = 200, *, provider: Provider | None = None) -> list[ConversationSummary]:
    return _resolve(provider).list_conversations(limit=limit)


def load_quota(*, provider: Provider | None = None) -> QuotaInfo | None:
    return _resolve(provider).load_quota()


def quota_hint(*, provider: Provider | None = None) -> str:
    """Why the quota block has no figures: the statusLine hook has not written the cache file yet."""
    return "" if Path(_resolve(provider).quota_path).exists() else QUOTA_NOT_SET_UP


def load_transcript(conv_id: str, stats_only: bool = False, *, provider: Provider | None = None,
                    max_messages: int | None = 30) -> Transcript:
    return _resolve(provider).load_transcript(conv_id, stats_only=stats_only, max_messages=max_messages)


def _messages_of(provider: Provider, conv_id: str) -> list[TranscriptMessage]:
    """Every message of a conversation: a search reads the whole transcript, not the last few messages."""
    return provider.load_transcript(conv_id, max_messages=None)[0]


def _desk_parts(provider: Provider | None, profile: DeskProfile | None) -> tuple[Provider, dict[str, Provider], str]:
    """Primary provider, every provider of the desk and the launcher name: from ``profile`` when given, else the one provider."""
    if profile is not None:
        return profile.primary, dict(profile.providers), profile.bin_name
    primary = _resolve(provider)
    return primary, {primary.name: primary}, primary.bin_name


def _new_view(interval: float, primary: Provider, providers: Mapping[str, Provider], bin_name: str,
              profile: DeskProfile | None) -> ViewState:
    """An empty ViewState for a desk. The provider filter only appears when the desk shows more than one provider.

    Pinning and the viewer's controls belong to a desk with a profile; a desk without one (tests, the loaders) has neither.
    """
    layout, accent = _layout_of(profile), _accent_of(profile)
    view = ViewState(interval=interval, refresh_in=math.ceil(interval), labels=desk_labels(primary.labels, accent),
                     bin_name=bin_name, new_provider=primary.name, desk_providers=tuple(providers) if len(providers) > 1 else (),
                     pinning=profile is not None, layout=layout, accent=accent)
    if profile is not None:  # the Agents filter, the full-path option, the scrollbar and the workspace order saved in config.json
        saved = read_settings(profile.config_dir)
        view.provider_filter = read_provider_filter(profile.config_dir, view.desk_providers)
        view.show_full_path = saved.show_full_path is True
        view.scrollbar = saved.scrollbar is not False
        view.workspace_sort = saved.workspace_sort or "recent"
    return view


def _layout_of(profile: DeskProfile | None) -> str:
    """Where the desk puts its context pane; a desk without a profile always has the columns."""
    return LAYOUT_COLUMNS if profile is None else profile.layout


def _accent_of(profile: DeskProfile | None) -> str:
    """The chrome accent the desk starts with: the provider's own colour for a desk without a profile or a single-provider one."""
    return BRAND_ACCENT if profile is None else profile.accent


def _owner_of(providers: Mapping[str, Provider], primary: Provider, name: str | None) -> Provider:
    """The provider called ``name``; an empty or unknown name is the primary one."""
    return providers.get(name or "", primary)


def _same_provider(first: str, second: str) -> bool:
    """The provider names agree, or one of them is unknown (a record that carries no provider)."""
    return not first or not second or first == second


def _same_conv(conv_id: str, provider: str, other_id: str, other_provider: str) -> bool:
    return conv_id == other_id and _same_provider(provider, other_provider)


def reload_state(state: ViewState, provider: Provider | None = None,
                 providers: Mapping[str, Provider] | None = None) -> None:
    """Re-read conversations of every provider of the desk, workspaces and quotas, keeping the current workspace if possible."""
    primary = _resolve(provider)
    desk = dict(providers) if providers else {primary.name: primary}
    previous = state.workspace
    if len(desk) > 1:
        state.conversations = merge_conversations(load_conversations(provider=each) for each in desk.values())
    else:
        state.conversations = load_conversations(provider=primary)
    if state.added_workspaces or state.hidden_workspaces:
        state.workspaces = discover_workspaces(
            state.conversations,
            added=state.added_workspaces,
            hidden=state.hidden_workspaces,
            order=state.workspace_sort,
        )
    else:
        state.workspaces = discover_workspaces(state.conversations, order=state.workspace_sort)
    state.workspace_index = state.workspaces.index(previous) if previous in state.workspaces else 0
    reload_quotas(state, primary, desk)
    state.provider_labels = {name: desk_labels(each.labels, state.accent) for name, each in desk.items()}


def reload_quotas(state: ViewState, provider: Provider | None = None,
                  providers: Mapping[str, Provider] | None = None) -> None:
    """Re-read the quota cache of every provider of the desk. Every provider's quota is kept, so the Right pane can
    switch providers without waiting for a refresh."""
    primary = _resolve(provider)
    desk = dict(providers) if providers else {primary.name: primary}
    quotas = {name: load_quota(provider=each) for name, each in desk.items()}
    hints = {name: "" if quotas[name] is not None else quota_hint(provider=each) for name, each in desk.items()}
    state.quotas, state.quota_hints = quotas, hints
    state.quota = quotas.get(primary.name)
    state.quota_hint = hints.get(primary.name, "")


def _quota_files_stamp(providers: Mapping[str, Provider]) -> tuple:
    """(path, mtime, size) of each provider's quota cache; a missing file reads as None."""
    stamp = []
    for each in providers.values():
        path = Path(each.quota_path)
        try:
            info = path.stat()
            stamp.append((str(path), info.st_mtime_ns, info.st_size))
        except OSError:
            stamp.append((str(path), None, None))
    return tuple(stamp)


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
        provider=active.provider or "",
    )


def _load_workspace_prefs(state: ViewState, workspaces_path: Path | None) -> None:
    """Copy the saved added/hidden workspaces into ``state``; no path means nothing to load."""
    if workspaces_path is None:
        return
    prefs = read_workspace_prefs(workspaces_path)
    state.added_workspaces = prefs.added
    state.hidden_workspaces = prefs.hidden


def build_snapshot(
    interval: float = REFRESH_SECONDS,
    workspaces_path: Path | None = None,
    provider: Provider | None = None,
    profile: DeskProfile | None = None,
) -> ViewState:
    """Build a fully loaded state for a one-off standalone render, with the first conversation selected."""
    primary, providers, bin_name = _desk_parts(provider, profile)
    state = _new_view(interval, primary, providers, bin_name, profile)
    _load_workspace_prefs(state, workspaces_path)
    reload_state(state, primary, providers=providers)
    state.selected = 1 if len(visible_items(state)) > 1 else 0
    state.now = datetime.now(timezone.utc)
    item = selected_item(state)
    if item is not None:
        state.transcript = load_transcript(item.conversation_id, provider=_owner_of(providers, primary, item.provider))
    return state


def build_pane_snapshot(
    pane: str,
    interval: float = REFRESH_SECONDS,
    state_path: Path | None = None,
    workspaces_path: Path | None = None,
    provider: Provider | None = None,
    profile: DeskProfile | None = None,
) -> ViewState:
    """Loaded state for a one-off tmux pane render (``--once --pane left|right``).

    The sidebar only lists conversations, so it reads no transcript. The context
    monitor shows only token stats, so it skips building the messages.
    """
    primary, providers, bin_name = _desk_parts(provider, profile)
    state = _new_view(interval, primary, providers, bin_name, profile)
    _load_workspace_prefs(state, workspaces_path)
    reload_state(state, primary, providers=providers)
    state.now = datetime.now(timezone.utc)
    if pane == "right":
        active = read_active_state(state_path or default_state_path(profile if profile is not None else primary)) or ActiveState()
        state.pinned = pinned_for(active, state.conversations)
        if state.pinned is None:
            state.pinned_note = "Waiting for a new conversation…"
        else:
            owner = _owner_of(providers, primary, state.pinned.provider)
            state.transcript = load_transcript(state.pinned.conversation_id, stats_only=True, provider=owner)
    elif pane == "center":
        active = read_active_state(state_path or default_state_path(profile if profile is not None else primary)) or ActiveState()
        state.pinned = pinned_for(active, state.conversations)
        if state.pinned is not None:
            owner = _owner_of(providers, primary, state.pinned.provider)
            state.transcript = load_transcript(state.pinned.conversation_id, provider=owner)
    else:
        state.selected = 1 if len(visible_items(state)) > 1 else 0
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
        workspaces_path: Path | None = None,
        provider: Provider | None = None,
        reclaim: bool = False,
        profile: DeskProfile | None = None,
        idle_ttl: float = IDLE_TTL_MINUTES,
        idle_cap: int = IDLE_CAP,
        initial_notice: str = "",
        pins_file: Path | None = None,  # None: the shared pins file under the user config dir
        explicit: frozenset[str] = frozenset(),  # settings named on the command line, which config.json does not change
    ) -> None:
        if mode not in ("standalone", "left", "right", "center"):
            raise ValueError(f"unknown mode: {mode}")
        self.interval = interval
        self.mode = mode
        self.bridge = bridge
        self.provider, self.providers, bin_name = _desk_parts(provider, profile)  # primary provider, all of them, launcher name
        self.profile = profile
        self._names = profile.tmux if profile is not None else self.provider.tmux  # tmux names of this desk
        self._tmux = tmux
        # Only the right pane sweeps parked conversations on its refresh; ``reclaim`` is off unless the launcher asks.
        self.reclaim = reclaim
        self.idle_ttl = idle_ttl  # minutes
        self.idle_cap = idle_cap
        self.auto_exit = False  # the Auto exit setting: see _auto_exit_pass
        self._live_seen = time.time()  # last time a conversation pane was alive here (Auto exit)
        self._auto_exit_next = 0.0  # monotonic time of the next Auto exit check
        self.explicit = explicit
        self.pins_file = pins_file
        self.state_path = state_path or default_state_path(profile if profile is not None else self.provider)
        # None keeps widths in memory only; the CLI always passes the real layout file.
        self.layout_path = layout_path
        # None keeps added/hidden workspaces in memory only, so tests never touch the real file.
        self.workspaces_path = workspaces_path
        self.fd = sys.stdin.fileno() if fd is None else fd
        self.state = _new_view(interval, self.provider, self.providers, bin_name, profile)
        self.state.viewer = self._viewer_desk()  # the sidebar's keys and footer differ in a viewer desk
        self.state.settings_button = profile is not None  # the settings screen is offered
        self.state.terminal_button = profile is not None and tmux is not None  # the shell panel: only where a desk's tmux is in reach
        _load_workspace_prefs(self.state, workspaces_path)
        if layout_path is not None and mode == "standalone":
            saved = read_layout(layout_path)
            self.state.left_delta = saved.left_delta
            self.state.right_delta = saved.right_delta
        self._pane_width: int | None = None  # last width of this pane, to spot a border drag
        self._window_width: int | None = None  # last width of the workspace window, to tell a drag from an outer resize
        self._cache: dict[tuple[str, str, bool, bool], _CacheEntry] = {}  # keyed by (provider, conversation id, stats_only, full)
        self._refresh_gen = 0  # bumped by refresh_data(); entries without a stat key are only reused within a generation
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._pending = ""
        self._saved_attrs: list | None = None
        self._running = True
        self._resized = False
        self._wake_r: int | None = None  # read end of the signal self-pipe, set while run() is active
        self._last_frame: str | None = None  # last frame written, so an unchanged frame is not redrawn
        self._last_refresh = 0.0
        self._live_stamp: object | None = None  # run-marker stamp last acted on, see _poll_live
        self._notice_until = float("inf") if initial_notice else 0.0
        if initial_notice:
            self.state.message = initial_notice
        self._last_click: tuple[float, int] | None = None
        self._pending_view: tuple[float, ConversationSummary] | None = None  # viewer desks: (due time, item) to show
        self._active = ActiveState()
        self._state_mtime: int | None = None
        self._settings_mtime: int | None = -1  # config.json's mtime when last read; -1 makes the first pass read it
        self._last_pending_load = float("-inf")  # last time a pending Right pane read the conversation list
        self._current: str | None = None  # without the tmux bridge: the conversation opened or started here
        self._new_pending = False  # a session was started from New and the focus has not reached it yet
        self._current_prov = ""  # provider of ``_current``
        self._launch_state: ActiveState | None = None  # standalone agy: what resolve_new_conversation needs
        self._last_centre_check = float("-inf")  # sidebar of a viewer desk: last check that the centre pane is in place
        self._viewed: tuple[str, str] | None = None  # viewer: (conversation id, provider) shown last
        self._resume_confirm: tuple[str, str] | None = None  # viewer: conversation with a "running elsewhere" warning
        self._search = BodySearch(self._wake_loop)  # body search of the listed conversations, see _start_body_search
        self._wake_w: int | None = None  # write end of the wake pipe while run() is active
        self._anchored: tuple[str, str, str] | None = None  # (provider, conversation, query) the transcript was anchored for
        self._quota_job: QuotaJob | None = None  # the quota refresh running in the background, see _start_quota
        self._quota_stamp: tuple | None = None  # the quota cache files as last read, see _poll_quota_file
        if mode == "center":
            self.state.focus = "center"  # the viewer has no list to focus: its rule is the accent colour

    # ----- lifecycle -------------------------------------------------------

    def run(self) -> None:
        if not os.isatty(self.fd):
            raise SystemExit(f"{self.state.bin_name} needs an interactive terminal; use --once for a static frame")
        self._saved_attrs = termios.tcgetattr(self.fd)
        previous = self._install_signals()
        # Signals write a byte here (via set_wakeup_fd), so select() wakes at once instead of
        # waiting out its timeout.
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        old_wakeup = signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
        self._wake_r, self._wake_w = wake_r, wake_w
        try:
            self._enter_screen()
            self._live_stamp = self._live_stamp_all()
            self.refresh_data()
            self._loop()
        finally:
            self._search.cancel()
            self._search.join(SEARCH_STOP_SECONDS)  # the thread may still write to the pipe: stop it before the pipe closes
            self._leave_screen()
            self._wake_r = self._wake_w = None
            signal.set_wakeup_fd(old_wakeup)
            os.close(wake_r)
            os.close(wake_w)
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def _install_signals(self) -> dict[int, Callable | int | None]:
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGWINCH, signal.SIGTERM, signal.SIGINT)}
        signal.signal(signal.SIGWINCH, self._on_winch)
        signal.signal(signal.SIGTERM, self._on_terminate)
        # In a tmux pane SIGINT detaches the client, as Ctrl+C does; standalone it quits.
        signal.signal(signal.SIGINT, self._on_terminate if self.mode == "standalone" else self._on_interrupt)
        return previous

    def _on_winch(self, signum: int, frame: object) -> None:
        self._resized = True

    def _on_terminate(self, signum: int, frame: object) -> None:
        raise SystemExit(128 + signum)

    def _on_interrupt(self, signum: int, frame: object) -> None:
        self._detach_client()

    def _detach_client(self) -> None:
        """Ctrl+C in a desk pane: detach the tmux client showing this pane. The pane and its process keep running."""
        detach_pane_client(self._tmux_client(), os.environ.get("TMUX_PANE", ""))

    def _enter_screen(self) -> None:
        tty.setraw(self.fd)
        termios.tcflush(self.fd, termios.TCIFLUSH)
        mouse = MOUSE_ON if self.state.mouse_enabled else ""
        sys.stdout.write(ENTER_SCREEN + mouse + "\x1b[2J")
        sys.stdout.flush()
        self._last_frame = None  # the screen was cleared, so the next frame must be drawn in full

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
            self._poll_live()
            self._poll_quota()
            self._poll_quota_file()
            self._poll_search()
            self._auto_exit_pass()
            self._sync()
            self._draw()
            wait = self._last_refresh + self.interval - time.monotonic()
            if self._pending_view is not None:  # a single click not shown yet
                wait = min(wait, self._pending_view[0] - time.monotonic())
            watched = [self.fd] if self._wake_r is None else [self.fd, self._wake_r]
            ready, _, _ = select.select(watched, [], [], min(1.0, max(0.05, wait)))
            if self.fd in ready:
                self._read_input()
            if self._wake_r is not None and self._wake_r in ready:
                os.read(self._wake_r, 64)  # a signal woke us; the next pass handles its effect
            self._fire_due_view()

    def _wake_loop(self) -> None:
        """Called from the search thread: a byte on the wake pipe makes select() return, so a result is drawn at once."""
        fd = self._wake_w
        if fd is not None:
            try:
                os.write(fd, b"\0")
            except OSError:
                pass  # the pipe is full (a wake is already pending) or already closed

    def _live_stamp_all(self) -> object | None:
        """Run-marker stamp of every provider together, so one provider reporting None does not hide another's change."""
        if len(self.providers) == 1:
            return self.provider.live_stamp()
        stamps = tuple((name, each.live_stamp()) for name, each in self.providers.items())
        return None if all(value is None for _name, value in stamps) else stamps

    def _poll_live(self) -> None:
        """Refresh at once when a live session's run marker changed, at most once per LIVE_REFRESH_GAP."""
        stamp = self._live_stamp_all()
        if stamp is None or stamp == self._live_stamp:
            return
        if time.monotonic() - self._last_refresh < LIVE_REFRESH_GAP:
            return  # not stored, so the next pass (within a second) tries again
        self._live_stamp = stamp
        self.refresh_data()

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
        resized = self._resized
        self._resized = False
        if frame == self._last_frame and not resized:
            return
        self._last_frame = frame
        clear = "\x1b[2J" if resized else ""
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
        elif self.mode == "center":
            self._sync_viewed(now)
        self._sync_settings()
        self._sync_buttons()
        if self.mode in ("left", "right"):
            self._check_pane_drag()
        if self.mode == "left" and now - self._last_centre_check >= CENTRE_CHECK_SECONDS:
            self._last_centre_check = now
            self._keep_centre()
        clamp_selection(state)
        if self.mode == "left":
            state.current_id = self._current_id()
            state.current_provider = self._current_provider()
            state.transcript = None  # the sidebar lists conversations and never shows a transcript
        elif self.mode == "right":
            item = state.pinned
            state.transcript = None if item is None else self._transcript(item.conversation_id, stats_only=True, provider=item.provider)
        elif self.mode == "center":
            item = state.pinned
            query = self._active.query if item is not None else ""  # the sidebar's body search, when this conversation matched
            state.transcript = None if item is None else self._transcript(item.conversation_id, provider=item.provider, query=query)
            self._anchor_match(item, query)
        else:
            item = selected_item(state)
            query = "" if item is None else self._body_query_for(item.provider, item.conversation_id)
            state.transcript = None if item is None else self._transcript(item.conversation_id, provider=item.provider, query=query)
            self._anchor_match(item, query)

    def _anchor_match(self, item: ConversationSummary | None, query: str) -> None:
        """Viewer and standalone centre: the newest message that matches ``query`` goes to the top of the transcript.

        Done once per (conversation, query), so selecting the same conversation with another query moves the view again.
        """
        key = None if item is None or not query else (item.provider, item.conversation_id, query)
        if key == self._anchored:
            return
        self._anchored = key
        state = self.state
        state.transcript_scroll = 0
        state.transcript_anchor = None
        if key is not None and state.transcript is not None:
            state.transcript_anchor = find_match(state.transcript[0], query)

    def _sync_pinned(self, now: float) -> None:
        """Follow the shared state file; resolve a fresh conversation when none is named yet."""
        path = self.state_path
        mtime = _mtime(path)
        switched = mtime != self._state_mtime
        if switched:
            self._state_mtime = mtime
            self._active = read_active_state(path) or ActiveState()
            self._last_refresh = now  # a switch restarts the countdown
        # Re-reading the database every pass would be wasteful while waiting; a switch in the state file re-checks at once.
        due = now - self._last_pending_load >= PENDING_LOAD_SECONDS
        starter = self._provider_of(self._active.provider)
        if starter.needs_discovery and self._active.conversation_id is None and (switched or due):
            self._last_pending_load = now
            # Only the provider that is starting a session is read here; the merged list is refreshed by refresh_data().
            listed = load_conversations(provider=starter)
            if len(self.providers) == 1:
                self.state.conversations = listed
            found = resolve_new_conversation(listed, self._active)
            if found is not None and (read_active_state(path) or ActiveState()) != self._active:
                # A switch landed while the list was read: follow it rather than write the pending state back over it.
                self._active = read_active_state(path) or ActiveState()
                self._state_mtime = _mtime(path)
                self._last_refresh = now
                found = None
            if found is not None:
                self._active = replace(
                    self._active,
                    conversation_id=found.conversation_id,
                    workspace_path=found.workspace_path or self._active.workspace_path,
                    title=found.title,
                    provider=starter.name,
                )
                try:
                    write_active_state(self._active, path)
                except OSError as exc:
                    self._notify(f"could not record new conversation: {exc.strerror or exc}")
                self._state_mtime = _mtime(path)
                self._last_refresh = now
        self.state.pinned = pinned_for(self._active, self.state.conversations)
        self.state.pinned_note = "" if self.state.pinned else "Waiting for a new conversation…"

    def _sync_viewed(self, now: float) -> None:
        """Viewer pane: show the conversation the state file names. A change of conversation reloads the list once."""
        path = self.state_path
        mtime = _mtime(path)
        if mtime != self._state_mtime:
            self._state_mtime = mtime
            self._active = read_active_state(path) or ActiveState()
            shown = (self._active.conversation_id or "", self._active.provider or "")
            if shown != self._viewed:
                self._viewed = shown
                self._resume_confirm = None
                self.state.transcript_scroll = 0
                self.refresh_data()  # the newly shown conversation may be new to the list
        self.state.pinned = pinned_for(self._active, self.state.conversations)

    def _keep_centre(self) -> None:
        """Sidebar of a viewer desk: put the viewer back when the centre pane has gone. Bridges without the method are skipped."""
        keep = getattr(self.bridge, "keep_centre", None)
        if keep is None:
            return
        try:
            keep()
        except (TmuxError, OSError):
            pass  # no workspace on this server: the next check tries again

    def _sync_settings(self) -> None:
        """Re-read config.json when its mtime changes, so the running desk follows the settings screen.

        Values named on the command line (``self.explicit``) keep the value they started with. The layout is not
        read here: it applies at the next start.
        """
        if self.profile is None:
            return
        mtime = _mtime(self.profile.config_dir / CONFIG_FILE)
        if mtime == self._settings_mtime:
            return
        self._settings_mtime = mtime
        saved = read_settings(self.profile.config_dir)
        state = self.state
        if "interval" not in self.explicit:
            self.interval = state.interval = REFRESH_SECONDS if saved.interval is None else saved.interval
        if "idle_ttl" not in self.explicit:
            self.idle_ttl = IDLE_TTL_MINUTES if saved.idle_ttl is None else saved.idle_ttl
        if "idle_cap" not in self.explicit:
            self.idle_cap = IDLE_CAP if saved.idle_cap is None else saved.idle_cap
            if self.bridge is not None:
                self.bridge.idle_cap = self.idle_cap  # type: ignore[union-attr]
        state.mascot = saved.mascot is not False
        state.show_full_path = saved.show_full_path is True
        state.scrollbar = saved.scrollbar is not False
        self.auto_exit = saved.auto_exit is True
        sort = saved.workspace_sort or "recent"
        if sort != state.workspace_sort:
            state.workspace_sort = sort
            self._resort_workspaces()
        if state.desk_providers:
            state.provider_filter = read_provider_filter(self.profile.config_dir, state.desk_providers)
        accent = saved.accent or (BRAND_ACCENT if self.profile.single else DEFAULT_ACCENT)
        if accent != state.accent:
            self._apply_accent(accent)
        if "provider" not in self.explicit and len(self.providers) > 1:  # only desk-cli chooses a provider for new sessions
            name = resolve_default_provider(None, list(self.providers), self.profile.config_dir)
            if name != self.provider.name:
                self.provider = self.providers[name]
                if self.bridge is not None:
                    self.bridge.provider = self.provider  # type: ignore[union-attr]
                state.labels = desk_labels(self.provider.labels, state.accent)
            state.new_provider = name

    def _apply_accent(self, accent: str) -> None:
        """Repaint the desk in ``accent``: this pane's labels and, when the pane can reach tmux, the active border."""
        state = self.state
        state.accent = accent
        state.labels = desk_labels(self.provider.labels, accent)
        state.provider_labels = {name: desk_labels(each.labels, accent) for name, each in self.providers.items()}
        if self._tmux is not None:
            try:
                self._tmux.run("set-option", "-w", "-t", self._names.session, "pane-active-border-style",
                               f"fg={state.labels.accent_tmux}")
            except (TmuxError, OSError):
                pass  # no workspace on this server: the border keeps its colour until the next start

    def _open_settings(self) -> None:
        """Open the settings screen in a tmux popup over the desk. Standalone, it only says so."""
        if self.profile is None:
            return
        if self._tmux is None:
            self._notify("settings: open them in the desk's tmux window")
            return
        command = pane_shell_command(["--settings"], provider=self.provider, socket=self._tmux.socket, profile=self.profile)
        cols, rows = SETTINGS_POPUP_SIZE
        try:
            self._tmux.run("display-popup", "-E", "-w", cols, "-h", rows, "-T", " Settings ", command)
        except (TmuxError, OSError) as exc:
            self._notify(f"settings: {exc}")  # e.g. a tmux without display-popup (3.2 or later)

    def _toggle_terminal(self) -> None:
        """The [>_] button: the same toggle as the F8 key (``tmux_launcher.toggle_tool_panel``), run by tmux."""
        if self.profile is None or self._tmux is None:
            self._notify("shell panel: open it in the desk's tmux window")
            return
        command = tool_command_line(["--tool-panel", "toggle"], self._tmux.socket, self.provider, self.profile, self.state_path)
        try:
            self._tmux.run("run-shell", "-b", command)
        except (TmuxError, OSError) as exc:
            self._notify(f"shell panel: {exc}")

    def _sync_buttons(self) -> None:
        """Place the [Set] and [>_] buttons on the panes that are shown now (``ui.button_homes``): one place each, never both on one pane."""
        if self._tmux is None or self.profile is None:
            return
        try:
            left, right = shown_sides(self._tmux)
            shown = tool_shown(self._tmux)
        except TmuxError:
            return  # the workspace is not readable yet: the last placement stays
        self.state.settings_home, self.state.terminal_home = button_homes(left, right)
        self.state.terminal_open = shown

    def _provider_of(self, name: str | None) -> Provider:
        """The provider called ``name``; an empty or unknown name is the desk's primary provider."""
        return self.providers.get(name or "", self.provider)

    def _provider_for(self, item: ConversationSummary | None) -> Provider:
        """The provider that owns ``item``, or the primary one for the New row."""
        return self._provider_of(None if item is None else item.provider)

    def _transcript(self, conv_id: str, stats_only: bool = False, provider: str = "", query: str = "") -> Transcript:
        """Transcript of ``conv_id`` of ``provider`` (the primary one when empty), reused while its file is unchanged.

        With a ``query`` (a body search matched this conversation) every message is read, so the matching part can be
        shown even when it is older than the last few messages.

        A conversation with no transcript file has no stat key, so its entry is only
        reused within the current refresh generation.
        """
        owner = self._provider_of(provider)
        full = bool(query)
        key = (owner.name, conv_id, stats_only, full)
        stat_key = owner.transcript_stamp(conv_id)
        cached = self._cache.get(key)
        if cached is not None:
            cached_stat, cached_gen, transcript = cached
            if (stat_key is not None and cached_stat == stat_key) or (stat_key is None and cached_gen == self._refresh_gen):
                return transcript
        if full:
            transcript = load_transcript(conv_id, stats_only=stats_only, provider=owner, max_messages=None)
        else:
            transcript = load_transcript(conv_id, stats_only=stats_only, provider=owner)
        self._cache.pop(key, None)  # re-inserted below so it counts as the newest entry
        self._cache[key] = (stat_key, self._refresh_gen, transcript)
        while len(self._cache) > TRANSCRIPT_CACHE_SIZE:
            del self._cache[next(iter(self._cache))]
        return transcript

    def refresh_data(self) -> None:
        # The focus is kept on its conversation, not its row number, so a reordered list does not move it.
        focus = selected_item(self.state)
        focus_id = None if focus is None else focus.conversation_id
        focus_provider = "" if focus is None else focus.provider
        tracking = self._tracks_current(focus_id, focus_provider)
        # Re-read the file so a change made in another pane shows up on the next refresh.
        _load_workspace_prefs(self.state, self.workspaces_path)
        if len(self.providers) == 1:
            reload_state(self.state, self.provider)
        else:
            reload_state(self.state, self.provider, providers=self.providers)
        self._resolve_launched()
        self._reload_pins()
        self._refresh_gen += 1
        self._last_refresh = time.monotonic()
        self._follow_focus(focus_id, focus_provider, tracking)
        if self.mode == "right" and self.reclaim:
            self._reclaim_hidden()

    def _pins_file(self) -> Path:
        return self.pins_file if self.pins_file is not None else pins_path()

    def _reload_pins(self) -> None:
        """Read the pins file into the sidebar's markers. Pins belong to conversations, so a restart shows the same ones."""
        if not self.state.pinning or self.mode != "left":
            return
        self.state.pinned_keys = load_pins(self._pins_file())

    def _toggle_pin(self, item: ConversationSummary | None) -> None:
        """Pin or unpin ``item`` in the shared pins file. Any live conversation can be pinned, wherever it runs;
        a closed one cannot."""
        if item is None:
            self._notify("Nothing to pin: select a conversation")
            return
        provider = item.provider or self.provider.name
        key = (provider, item.conversation_id)
        path = self._pins_file()
        if key not in load_pins(path) and not item.is_alive:
            self._notify("closed: open it to pin")  # a pinned conversation that has since closed can still be unpinned
            return
        try:
            pinned, moved = flip_pin(path, provider, item.conversation_id, server=self._pin_server())
        except OSError as exc:
            self._notify(f"pin failed: {exc}")
            return
        here = pinned and self._pane_in_desk(item, provider)
        self._reload_pins()
        if moved is not None:
            self._notify("corrupt pins.json moved aside")
        elif not pinned:
            self._notify(f"unpinned: {item.title}")
        elif here:
            self._notify(f"pinned: {item.title}")
        else:
            self._notify(f"pinned: running outside {self.state.bin_name}")

    def _pin_server(self) -> str | None:
        """The tmux socket a pin made now is tied to when the setting is "while running"; None for a pin that lasts."""
        if self.profile is None or read_settings(self.profile.config_dir).pin_lifetime != PIN_LIFETIME_RUNNING:
            return None
        return self._tmux_client().socket

    def _pane_in_desk(self, item: ConversationSummary, provider: str) -> bool:
        """True when a live pane of this desk runs ``item``. The centre pane is stamped first when it shows ``item``
        and carries no id yet."""
        try:
            tmux = self._tmux_client()
            if item.conversation_id == self._current_id():
                stamp_centre_pane(tmux, item.conversation_id, provider)
            return conv_has_pane(tmux, item.conversation_id, provider)
        except (TmuxError, OSError):
            return False  # no workspace session on this server: the conversation runs elsewhere

    def _reclaim_hidden(self) -> None:
        """Sweep parked conversations: idle past the TTL, or above the idle cap. Then the centre's idle conversation, when
        it is due by the TTL; its pane is replaced by the transcript viewer. No workspace means nothing to sweep."""
        try:
            reclaim_hidden(self._tmux_client(), self.provider, self.idle_ttl, self.idle_cap, providers=self.providers,
                           pins_file=self._pins_file())
            reclaim_centre = getattr(self.bridge, "reclaim_centre", None)
            if reclaim_centre is not None and self.idle_ttl > 0:
                reclaim_centre(self.idle_ttl, pins_file=self._pins_file())
        except (TmuxError, OSError):
            pass  # no workspace session on this server, or no tmux binary: the next refresh tries again

    def _auto_exit_pass(self) -> None:
        """Right pane of a desk with Auto exit on: stop the desk once no conversation pane is alive and no client has
        given input for AUTO_EXIT_SECONDS. A live pane restarts the clock, so the clock counts from the later of the last
        input and the last time a pane was alive; a desk left untouched from its start stops after that long.
        """
        now = time.monotonic()
        if not (self.auto_exit and self.mode == "right" and self.reclaim) or now < self._auto_exit_next:
            return
        self._auto_exit_next = now + AUTO_EXIT_CHECK_SECONDS
        wall = time.time()
        try:
            tmux = self._tmux_client()
            live = running_agent_panes(tmux) or busy_tool_panes(tmux)  # a tool panel's job keeps the desk up, an idle shell does not
            if live:
                self._live_seen = wall
            last_input = last_input_time(tmux, wall)
            if live or not auto_exit_due(wall, max(last_input, self._live_seen)):
                return
            kill_workspace(tmux)  # this desk's own private server: the pane that runs this code goes with it
        except (TmuxError, OSError):
            return  # no workspace on this server: nothing to stop
        self._running = False

    def _tracks_current(self, focus_id: str | None, focus_provider: str = "") -> bool:
        """True when the focus is on the current conversation, or on New while that conversation is not listed yet."""
        current_id = self._current_id()
        if focus_id is not None:
            return current_id is not None and _same_conv(focus_id, focus_provider, current_id, self._current_provider())
        if current_id is None:
            return self._new_pending
        return self._row_of(current_id, self._current_provider()) is None

    def _follow_focus(self, focus_id: str | None, focus_provider: str, tracking: bool) -> None:
        """Point the focus at its conversation's row in the reloaded list. A focus on New stays on row 0."""
        current_id = self._current_id()
        current_provider = self._current_provider()
        if tracking and current_id is not None and (row := self._row_of(current_id, current_provider)) is not None:
            if focus_id is None or not _same_conv(current_id, current_provider, focus_id, focus_provider):
                self.state.transcript_scroll = 0
            self.state.selected = row
            self._new_pending = False
        elif focus_id is not None and (row := self._row_of(focus_id, focus_provider)) is not None:
            self.state.selected = row  # same conversation, so its scroll position is kept
        # Otherwise the row stays put (New, or a conversation that left the list); clamp_selection() keeps it in range.

    def _resolve_launched(self) -> None:
        """Standalone: name the conversation a fresh session created, once the list shows it."""
        launch = self._launch_state
        if self._current is None and self._new_pending and launch is not None:
            launcher = self._provider_of(launch.provider)
            if launcher.needs_discovery:
                # Only the launching provider's conversations: the merged list also holds the other CLI's.
                # A record that names no provider is kept, as the agy resolver does.
                own = [conv for conv in self.state.conversations if not conv.provider or conv.provider == launcher.name]
                found = resolve_new_conversation(own, launch)
                if found is not None:
                    self._current = found.conversation_id
                    self._current_prov = found.provider or launcher.name

    def _current_id(self) -> str | None:
        """Conversation in the centre pane: the state file under the tmux sidebar, else the one this App opened."""
        if self.mode == "left" and self.bridge is not None:
            active = read_active_state(self.state_path)
            return None if active is None else active.conversation_id
        return self._current

    def _current_provider(self) -> str:
        """Provider of the conversation in the centre pane; empty when unknown."""
        if self.mode == "left" and self.bridge is not None:
            active = read_active_state(self.state_path)
            return "" if active is None or active.provider is None else active.provider
        return self._current_prov

    def _row_of(self, conv_id: str, provider: str = "") -> int | None:
        """Row of ``conv_id`` of ``provider`` in the list as it now stands, or None when it is not listed."""
        for row, item in enumerate(visible_items(self.state)):
            if item is not None and _same_conv(item.conversation_id, item.provider, conv_id, provider):
                return row
        return None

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
            if self.mode == "standalone":
                self._running = False
            else:  # a desk pane never quits on Ctrl+C: its process keeps running and the client detaches
                self._detach_client()
        elif state.dropdown_open:
            self._handle_dropdown_key(key)
        elif state.search_mode:
            self._handle_search_key(key)
        elif key == "," and self.profile is not None:
            self._open_settings()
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
                self._refresh_now()
        elif self.mode == "center":
            self._handle_viewer_key(key)
        elif key == "P" and self.mode == "left" and state.pinning:
            self._toggle_pin(selected_item(state))
        elif key == "w":
            self._open_dropdown()
        elif key == "f":
            self._open_agents()
        elif key == "N":
            self._cycle_new_provider()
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
            self._refresh_now()

    def _handle_search_key(self, key: str) -> None:
        state = self.state
        if key in ("\r", "\n"):
            state.search_mode = False
            self._start_body_search()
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
        mode = self.state.dropdown_mode
        if mode == "add":
            self._handle_dropdown_add_key(key)
        elif mode == "hidden":
            self._handle_dropdown_hidden_key(key)
        elif mode == "agents":
            self._handle_agents_key(key)
        else:
            self._handle_dropdown_list_key(key)

    def _handle_agents_key(self, key: str) -> None:
        """The Agents dropdown: move, toggle the highlighted provider with Enter or Space, close with Esc or f."""
        if key in ("up", "k"):
            self._move_dropdown_cursor(-1)
        elif key in ("down", "j"):
            self._move_dropdown_cursor(1)
        elif key in ("\r", "\n", " "):
            self._activate_dropdown_entry(self._clamp_dropdown_cursor())
        elif key in ("esc", "f"):
            self._close_dropdown()

    def _handle_dropdown_list_key(self, key: str) -> None:
        state = self.state
        if key == "esc" and state.workspace_query:  # Esc clears the search text and leaves it; the next Esc closes the box
            self._set_workspace_query("")
            state.workspace_search = False
            return
        if state.workspace_search:
            self._handle_workspace_search_key(key)
            return
        if key in ("up", "k"):
            self._move_dropdown_cursor(-1)
        elif key in ("down", "j"):
            self._move_dropdown_cursor(1)
        elif key in ("\r", "\n"):
            self._activate_dropdown_entry(self._clamp_dropdown_cursor())
        elif key == "/":
            state.workspace_search = True
        elif key == "a":
            self._open_add_box()
        elif key in ("d", "x"):
            self._remove_highlighted()
        elif key == "h":
            self._hide_highlighted()
        elif key == "H":
            if state.hidden_workspaces:
                self._enter_hidden_mode()
            else:
                self._notify("no hidden workspaces")
        elif key in ("esc", "w", "W"):
            self._close_dropdown()

    def _handle_workspace_search_key(self, key: str) -> None:
        """The search text takes the keys, as the conversation filter does: arrows move, Enter picks the highlighted workspace."""
        state = self.state
        if key in ("up", "down"):
            self._move_dropdown_cursor(-1 if key == "up" else 1)
        elif key in ("\r", "\n"):
            entry = self._highlighted()
            if entry is not None and entry.kind == "workspace" and not search_misses(state):
                self._activate_dropdown_entry(self._clamp_dropdown_cursor())
        elif key == "esc":  # the text is empty here (see _handle_dropdown_list_key): a second Esc closes the box
            self._close_dropdown()
        elif key in ("\x7f", "\x08"):
            self._set_workspace_query(state.workspace_query[:-1])
        elif len(key) == 1 and key.isprintable():
            self._set_workspace_query(state.workspace_query + key)

    def _set_workspace_query(self, query: str) -> None:
        """Set the search text. The highlight goes to the first match, or back to the current workspace once the text is empty."""
        state = self.state
        state.workspace_query = query
        entries = dropdown_entries(state)
        if query.strip():  # the first workspace that matches; ALL is not a match, it only stays on top
            state.dropdown_cursor = next((i for i, entry in enumerate(entries)
                                          if entry.kind == "workspace" and entry.value != ALL_WORKSPACES), 0)
        else:
            state.dropdown_cursor = next((i for i, entry in enumerate(entries)
                                          if entry.kind == "workspace" and entry.value == state.workspace), 0)
        state.dropdown_offset = 0
        state.dropdown_follow = True

    def _handle_dropdown_add_key(self, key: str) -> None:
        state = self.state
        if key == "esc":
            state.dropdown_mode = "list"
            state.workspace_input = ""
        elif key in ("\r", "\n"):
            self._submit_workspace_input()
        elif key == "\t":
            completed, matches = complete_directory(state.workspace_input)
            state.workspace_input = completed
            if not matches:
                self._notify("no matching directory")
            elif len(matches) > 1:
                shown = ", ".join(matches[:3]) + (", …" if len(matches) > 3 else "")
                self._notify(f"{len(matches)} matches: {shown}")
        elif key in ("\x7f", "\x08"):
            state.workspace_input = state.workspace_input[:-1]
        elif key == "\x15":  # Ctrl+U clears the whole path
            state.workspace_input = ""
        elif len(key) == 1 and key.isprintable():
            state.workspace_input += key

    def _handle_dropdown_hidden_key(self, key: str) -> None:
        state = self.state
        if key in ("up", "k"):
            self._move_dropdown_cursor(-1)
        elif key in ("down", "j"):
            self._move_dropdown_cursor(1)
        elif key in ("\r", "\n"):
            self._activate_dropdown_entry(self._clamp_dropdown_cursor())
        elif key in ("h", "u"):
            entry = self._highlighted()
            if entry is not None and entry.kind == "hidden_ws":
                self._unhide(entry.value)
        elif key in ("d", "x"):
            entry = self._highlighted()
            if entry is not None and entry.kind == "hidden_ws" and entry.value in state.added_workspaces:
                self._forget_hidden_workspace(entry.value)
            else:
                self._notify("press Enter or h to unhide")
        elif key in ("esc", "H", "left"):
            self._enter_list_mode()
        elif key in ("w", "W"):
            self._close_dropdown()

    def _move(self, step: int) -> None:
        if self.state.focus == "center":
            self._scroll_transcript(-step)
            return
        self._move_selection(step)

    def _move_selection(self, step: int) -> None:
        state = self.state
        state.list_follow = True
        count = len(visible_items(state))
        new = min(max(0, state.selected + step), count - 1)
        if new != state.selected:
            state.selected = new
            state.transcript_scroll = 0

    def _scroll_list(self, step: int) -> None:
        """Wheel over the list: move the view only; the focus stays on its conversation."""
        self.state.list_follow = False
        self.state.list_offset = max(0, self.state.list_offset + step)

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
        state.list_follow = True
        state.transcript_scroll = 0

    def _set_query(self, query: str) -> None:
        state = self.state
        if query != state.query:
            self._drop_body_search()  # results of the query it replaces are superseded
        state.query = query
        state.selected = 0
        state.list_offset = 0
        state.list_follow = True
        state.transcript_scroll = 0

    def _start_body_search(self) -> None:
        """Enter in the search box: search the message text of the listed conversations for the query, on a thread."""
        query = self.state.query.strip()
        self._drop_body_search()
        if not query:
            return
        self.state.searching = True
        self._search.start(query, self._body_sources())

    def _drop_body_search(self) -> None:
        """Forget the body search: cancel a running one and clear its matches. The viewer stops showing the match at once."""
        state = self.state
        self._search.cancel()
        changed = bool(state.body_query or state.body_hits)
        state.searching = False
        state.body_query, state.body_hits = "", {}
        if changed:
            self._publish_query()

    def _body_sources(self) -> list[Source]:
        """One search source per listed conversation: its key, its transcript file, and its messages."""
        sources: list[Source] = []
        for conv in self.state.conversations:
            owner = self._provider_for(conv)
            sources.append(((conv.provider, conv.conversation_id), partial(owner.transcript_path, conv.conversation_id),
                            partial(_messages_of, owner, conv.conversation_id)))
        return sources

    def _poll_search(self) -> None:
        """Pick up a finished body search. A run for an old query never gets here: changing the query cancelled it."""
        result = self._search.take()
        self.state.searching = self._search.busy
        if result is None:
            return
        query, hits = result
        self.state.body_query, self.state.body_hits = query, hits
        self._publish_query()
        count = len(hits)
        self._notify(f"{count} conversation{'s' if count != 1 else ''} with matching text" if count
                     else "no conversation text matches")

    def _set_bridge_query(self, item: ConversationSummary | None) -> None:
        """The query the bridge writes with the next switch or resume: the body search's, when ``item`` is one of its matches."""
        if self.bridge is not None:
            self.bridge.query = "" if item is None else self._body_query_for(item.provider, item.conversation_id)  # type: ignore[union-attr]

    def _body_query_for(self, provider: str, conv_id: str) -> str:
        """The body search's query when the conversation is one of its matches, else ""."""
        return self.state.body_query if (provider, conv_id) in self.state.body_hits else ""

    def _publish_query(self) -> None:
        """The sidebar writes the body query into the state file for the conversation the viewer shows, so the viewer
        shows that match. The bridge gives the same query to every switch it makes."""
        if self.mode != "left" or self.bridge is None:
            return
        active = read_active_state(self.state_path)
        if active is None:
            return
        query = self._body_query_for(active.provider or "", active.conversation_id or "")
        self.bridge.query = query  # type: ignore[union-attr]
        if active.query != query:
            write_active_state(replace(active, query=query), self.state_path)

    def _open_agents(self) -> None:
        """Open the Agents dropdown under its row: one checkbox per provider of the desk. Does nothing for one provider."""
        state = self.state
        if not state.desk_providers:
            return
        state.dropdown_open = True
        state.dropdown_mode = "agents"
        state.dropdown_cursor = 0
        state.dropdown_offset = 0
        state.dropdown_follow = True
        state.workspace_input = ""
        state.focus = "list"

    def _toggle_agent(self, name: str) -> None:
        """Pick or drop provider ``name`` from the Agents filter. Nothing picked, or every provider, shows them all."""
        state = self.state
        picked = set(state.provider_filter) ^ {name}
        state.provider_filter = tuple(each for each in state.desk_providers if each in picked)
        state.selected = 0
        state.list_offset = 0
        state.list_follow = True
        state.transcript_scroll = 0
        self._save_view_setting({"provider_filter": list(state.provider_filter)})
        self._notify(f"agents: {', '.join(selected_providers(state)) or 'all'}")

    def _open_add_box(self) -> None:
        """[+ Add] or ``a``: the folder browser in a tmux popup. Standalone, or when the popup cannot open, the add-path
        box replaces the selector's rows until Esc or Enter."""
        state = self.state
        state.workspace_search = False  # the add takes the keys, not the search text; the query still filters the list
        if self._tmux is not None and self.profile is not None:
            try:
                open_folder_browser(self._tmux, self.provider, self.profile, start=state.workspace,
                                    workspaces_path=self.workspaces_path)
            except (TmuxError, OSError) as exc:
                self._notify(f"folder browser: {exc}")  # e.g. a tmux without display-popup (3.2 or later)
            else:
                self.refresh_data()  # at once: a later save of the stale lists would drop the new folder
                return
        state.dropdown_mode = "add"
        state.workspace_input = ""

    def _save_view_setting(self, changes: dict[str, object]) -> None:
        """Save a view option to config.json. The desk keeps the new value for this run even when the save fails."""
        if self.profile is None:
            return
        try:
            write_config(self.profile.config_dir, changes)
        except OSError as exc:
            self._notify(f"not saved: {exc.strerror or exc}")

    def _open_dropdown(self) -> None:
        state = self.state
        state.dropdown_open = True
        state.dropdown_mode = "list"
        state.workspace_input = ""
        # The cursor starts on the current workspace: the full-path toggle is the first row, so it is not the index
        entries = dropdown_entries(state)
        state.dropdown_cursor = next((i for i, entry in enumerate(entries)
                                      if entry.kind == "workspace" and entry.value == state.workspace), 0)
        state.focus = "list"

    def _close_dropdown(self) -> None:
        state = self.state
        state.dropdown_open = False
        state.dropdown_mode = "list"
        state.workspace_input = ""
        state.workspace_query = ""  # closing the box resets its search
        state.workspace_search = False

    def _enter_list_mode(self) -> None:
        state = self.state
        state.dropdown_mode = "list"
        state.dropdown_cursor = 0
        state.dropdown_offset = 0
        state.dropdown_follow = True

    def _enter_hidden_mode(self) -> None:
        state = self.state
        state.dropdown_mode = "hidden"
        state.dropdown_cursor = 0
        state.dropdown_offset = 0
        state.dropdown_follow = True

    def _apply_dropdown(self, index: int) -> None:
        state = self.state
        state.workspace_index = min(max(0, index), len(state.workspaces) - 1)
        self._close_dropdown()
        state.selected = 0
        state.list_offset = 0
        state.list_follow = True
        state.transcript_scroll = 0

    def _activate_dropdown_entry(self, index: int) -> None:
        """Run the dropdown row at ``index``: pick a workspace or open the add/hidden views."""
        state = self.state
        entries = dropdown_entries(state)
        if not 0 <= index < len(entries):
            return
        entry = entries[index]
        if entry.kind == "workspace":
            self._apply_dropdown(state.workspaces.index(entry.value))  # entry rows are not workspace indexes any more
        elif entry.kind == "hidden_menu":
            state.workspace_search = False
            self._enter_hidden_mode()
        elif entry.kind == "back":
            self._enter_list_mode()
        elif entry.kind == "hidden_ws":
            self._unhide(entry.value)
        elif entry.kind == "provider":
            self._toggle_agent(entry.value)

    def _cycle_new_provider(self) -> None:
        """Step the New row's provider to the next installed one. Every step is saved to config.json at once, so it survives a restart."""
        state = self.state
        names = state.desk_providers
        if len(names) < 2:
            return
        index = names.index(state.new_provider) if state.new_provider in names else -1
        name = names[(index + 1) % len(names)]
        state.new_provider = name  # shown and used at once, even when the save below fails
        if self.profile is not None:
            try:
                write_default_provider(self.profile.config_dir, name)
            except OSError as exc:
                self._notify(f"{name} for this run only; could not save the default: {exc.strerror or exc}")
                return
        self._notify(f"new conversations start with {name}")

    def _move_dropdown_cursor(self, step: int) -> None:
        state = self.state
        last = max(0, len(dropdown_entries(state)) - 1)
        state.dropdown_cursor = min(max(0, state.dropdown_cursor + step), last)
        state.dropdown_follow = True

    def _scroll_dropdown(self, step: int) -> None:
        """Wheel over the box: move the view only; the highlight stays on its entry. Drawing clamps the offset."""
        self.state.dropdown_follow = False
        self.state.dropdown_offset = max(0, self.state.dropdown_offset + step)

    def _clamp_dropdown_cursor(self) -> int:
        """Keep the cursor on an existing row (the rows change when workspaces are added or hidden)."""
        last = max(0, len(dropdown_entries(self.state)) - 1)
        self.state.dropdown_cursor = min(max(0, self.state.dropdown_cursor), last)
        return self.state.dropdown_cursor

    def _highlighted(self) -> DropdownEntry | None:
        entries = dropdown_entries(self.state)
        if not entries:
            return None
        return entries[self._clamp_dropdown_cursor()]

    # ----- workspace add / remove / hide -----------------------------------

    def _label(self, path: str) -> str:
        """How the desk names workspace ``path``: its folder name, with parent folders when another workspace shares it."""
        return workspace_names(self.state).get(path, workspace_label(path))

    def _current_workspace_prefs(self) -> WorkspacePrefs:
        return WorkspacePrefs(added=tuple(self.state.added_workspaces), hidden=tuple(self.state.hidden_workspaces))

    def _resort_workspaces(self) -> None:
        """Rebuild the workspace list in the current sort order; the active workspace stays selected."""
        state = self.state
        previous = state.workspace
        state.workspaces = discover_workspaces(state.conversations, added=state.added_workspaces,
                                               hidden=state.hidden_workspaces, order=state.workspace_sort)
        state.workspace_index = state.workspaces.index(previous) if previous in state.workspaces else 0

    def _commit_workspace_prefs(self, prefs: WorkspacePrefs, select: str | None = None) -> bool:
        """Save ``prefs`` and rebuild the workspace list, keeping the active workspace when it is still listed.

        ``select`` switches to that workspace instead. Returns False, with an error
        notice, when the file cannot be written; the in-memory state is then left alone.
        """
        state = self.state
        if self.workspaces_path is not None:
            try:
                write_workspace_prefs(prefs, self.workspaces_path)
            except OSError as exc:
                self._notify(f"could not save workspaces: {exc.strerror or exc}")
                return False
        previous = state.workspace
        state.added_workspaces = prefs.added
        state.hidden_workspaces = prefs.hidden
        state.workspaces = discover_workspaces(state.conversations, added=prefs.added, hidden=prefs.hidden,
                                               order=state.workspace_sort)
        target = select if select is not None else previous
        if target in state.workspaces:
            state.workspace_index = state.workspaces.index(target)
        else:
            state.workspace_index = 0  # the active workspace was hidden or removed: fall back to ALL
        if select is not None or state.workspace != previous:
            state.selected = 0
            state.list_offset = 0
            state.list_follow = True
            state.transcript_scroll = 0
        return True

    def _submit_workspace_input(self) -> None:
        state = self.state
        norm = normalize_workspace_path(state.workspace_input)
        if not norm:
            self._notify("enter a directory path")
            return
        if not Path(norm).is_dir():
            self._notify(f"not a directory: {norm}")
            return
        prefs, norm = add_workspace(self._current_workspace_prefs(), norm)
        if not self._commit_workspace_prefs(prefs, select=norm):
            return  # the path stays in the box so the save can be retried
        self._close_dropdown()
        self._notify(f"added workspace: {self._label(norm)}")

    def _remove_highlighted(self) -> None:
        """Forget the highlighted user-added folder. Auto-discovered folders can only be hidden."""
        state = self.state
        entry = self._highlighted()
        if entry is None or entry.kind != "workspace" or entry.value == ALL_WORKSPACES:
            self._notify("cannot remove this item")
            return
        path = entry.value
        if path not in state.added_workspaces:
            self._notify("auto-discovered workspace: press h to hide")
            return
        if not self._commit_workspace_prefs(remove_workspace(self._current_workspace_prefs(), path)):
            return
        label = self._label(path)
        if path in state.workspaces:
            self._notify(f"removed {label} from added folders; it is still auto-discovered: press h to hide")
        else:
            self._notify(f"removed workspace: {label}")

    def _hide_highlighted(self) -> None:
        entry = self._highlighted()
        if entry is None or entry.kind != "workspace":
            self._notify("cannot hide this item")
            return
        if entry.value == ALL_WORKSPACES:
            self._notify("cannot hide ALL workspaces")
            return
        if self._commit_workspace_prefs(hide_workspace(self._current_workspace_prefs(), entry.value)):
            self._notify(f"hidden: {self._label(entry.value)} (H to view hidden)")

    def _unhide(self, path: str) -> None:
        if self._commit_workspace_prefs(unhide_workspace(self._current_workspace_prefs(), path)):
            self._after_hidden_change(f"unhidden: {self._label(path)}")

    def _forget_hidden_workspace(self, path: str) -> None:
        """Remove a hidden, user-added folder from both lists."""
        prefs = unhide_workspace(remove_workspace(self._current_workspace_prefs(), path), path)
        if not self._commit_workspace_prefs(prefs):
            return
        label = self._label(path)
        if path in self.state.workspaces:
            self._after_hidden_change(f"removed from added folders; still auto-discovered: {label}")
        else:
            self._after_hidden_change(f"removed workspace: {label}")

    def _after_hidden_change(self, message: str) -> None:
        if self.state.hidden_workspaces:
            self._clamp_dropdown_cursor()
        else:
            self._enter_list_mode()  # nothing left to show in the hidden view
        self._notify(message)

    # ----- pane widths -----------------------------------------------------

    def _resize_key(self, key: str) -> None:
        if self.mode == "standalone":
            self._resize_standalone(key)
        elif self.mode == "center":
            if key == "=":  # the viewer has no border of its own to move: only the reset applies
                self._resize_tmux_pane(key)
        elif self.mode == "right" and self.state.layout == LAYOUT_BOTTOM and key != "=":
            self._notify("the bottom pane spans the window: press [ ] in the sidebar to change its width")
        else:
            self._resize_tmux_pane(key)

    # ----- viewer (the centre pane while no CLI runs) -----------------

    def _handle_viewer_key(self, key: str) -> None:
        if key in ("\r", "\n"):
            self._resume_viewed()
        elif key == "n":
            self._new_from_viewer()
        elif key in ("up", "k"):
            self._scroll_transcript(1)
        elif key in ("down", "j"):
            self._scroll_transcript(-1)
        elif key == "K":
            self._scroll_transcript(SCROLL_STEP)
        elif key == "J":
            self._scroll_transcript(-SCROLL_STEP)
        elif key == "r":
            self._refresh_now()

    def _known_ids(self) -> list[str]:
        return [conv.conversation_id for conv in self.state.conversations]

    def _viewer_desk(self) -> bool:
        return self.profile is not None and self.profile.viewer

    def _viewer_has_centre(self) -> bool:
        """False once this viewer is parked: keys already queued in its terminal must not start anything any more."""
        own = os.environ.get("TMUX_PANE", "")
        owns = getattr(self.bridge, "owns_centre", None)
        if self.mode != "center" or not own or owns is None:
            return True
        try:
            return bool(owns(own))
        except (TmuxError, OSError):
            return False

    def _resume_viewed(self) -> None:
        """The viewer's Resume (Enter or the bar): resume the conversation it shows."""
        if not self._viewer_has_centre():
            return
        self._resume_item(self.state.pinned)

    def _resume_item(self, item: ConversationSummary | None) -> None:
        """Resume ``item``: its live pane is swapped in, or its CLI starts with resume.

        A conversation running outside this desk gets one warning; the next press (or double click) resumes it.
        """
        self._pending_view = None
        if item is None:
            self._notify("nothing to resume: pick a conversation on the left")
            return
        provider = item.provider or self.provider.name
        key = (item.conversation_id, provider)
        try:
            here = conv_has_pane(self._tmux_client(), item.conversation_id, provider)
        except (TmuxError, OSError):
            here = False  # no workspace on this server: nothing runs in this desk
        if not here and item.is_alive and self._resume_confirm != key:
            self._resume_confirm = key
            again = "double-click again" if self.mode == "left" else "press Enter again"
            self._notify(f"running elsewhere: {again} to resume it here")
            return
        self._resume_confirm = None
        self._set_bridge_query(item)
        try:
            self.bridge.resume(item, self._known_ids())  # type: ignore[union-attr]
        except (OSError, RuntimeError) as exc:
            self._notify(f"resume failed: {exc}")
            return
        self._notify(f"resumed: {item.title}")

    def _click_viewed_item(self, index: int) -> None:
        """Viewer desks: one click shows the conversation after VIEW_DELAY_SECONDS (its live pane swaps in, and no CLI
        starts). A second click on the same row within the double-click window resumes it; one that comes inside the
        delay does so without showing the transcript first."""
        now = time.monotonic()
        previous = self._last_click
        item = visible_items(self.state)[index]
        if previous is not None and previous[1] == index and now - previous[0] <= DOUBLE_CLICK_SECONDS:
            self._last_click = None
            self._resume_item(item)
            return
        self._last_click = (now, index)
        self._pending_view = (now + VIEW_DELAY_SECONDS, item)

    def _fire_due_view(self, now: float | None = None) -> None:
        """Show the pending single click once its delay has passed."""
        pending = self._pending_view
        if pending is None or (time.monotonic() if now is None else now) < pending[0]:
            return
        self._pending_view = None
        self._view_item(pending[1])
        if self._last_click is not None:
            # Stamped again after showing: a second click is read only once the switch is done, so its time must not count.
            self._last_click = (time.monotonic(), self._last_click[1])

    def _view_item(self, item: ConversationSummary) -> None:
        """Show ``item`` in the viewer; no CLI starts. The sidebar keeps the keyboard focus."""
        self._set_bridge_query(item)
        try:
            self.bridge.switch(item, target_workspace(self.state), self._known_ids())  # type: ignore[union-attr]
        except (OSError, RuntimeError) as exc:
            self._notify(f"switch failed: {exc}")
            return
        self._keep_sidebar_focus()
        self._notify(f"viewing: {item.title}")

    def _keep_sidebar_focus(self) -> None:
        """A switch selects the centre pane; the sidebar selects itself again so the keys keep working here."""
        own = os.environ.get("TMUX_PANE", "")
        if not own:
            return
        try:
            self._tmux_client().run("select-pane", "-t", own)
        except (TmuxError, OSError):
            pass

    def _new_from_viewer(self) -> None:
        """Start a new conversation in the folder being viewed; its CLI runs at once."""
        if not self._viewer_has_centre():
            return
        item = self.state.pinned
        workspace = str(Path.home()) if item is None else item.workspace_path
        self._set_bridge_query(None)
        try:
            self.bridge.switch(None, workspace, self._known_ids(), provider=self.provider.name)  # type: ignore[union-attr]
        except (OSError, RuntimeError) as exc:
            self._notify(f"could not start: {exc}")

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
            self._tmux = Tmux(names=self._names)
        return self._tmux

    def _resize_tmux_pane(self, key: str) -> None:
        """``[`` narrows the pane's left edge and ``]`` widens its right edge; ``=`` resets all three."""
        try:
            if key == "=":
                left, centre, right = reset_pane_widths(self._tmux_client(), layout_path=self.layout_path)
                self._pane_width = left if self.mode == "left" else right
                if self.state.layout == LAYOUT_BOTTOM:  # the strip's width is the window's, so it is not a column count
                    self._notify(f"pane widths reset to {left}/{centre} columns")
                else:
                    self._notify(f"pane widths reset to {left}/{centre}/{right} columns")
                return
            pane = os.environ.get("TMUX_PANE")
            if not pane:
                self._notify("pane resize needs tmux (TMUX_PANE is not set)")
                return
            self._tmux_client().resize_pane(pane, "L" if key == "[" else "R", RESIZE_STEP)
            save_current_tmux_widths(self._tmux_client(), self.layout_path)
            self._pane_width = self._size()[0]
        except (TmuxError, ValueError, OSError) as exc:
            self._notify(f"resize failed: {exc}")

    def _check_pane_drag(self) -> None:
        """Persist widths after a tmux border drag, or re-apply saved widths after an outer resize.

        The first valid observation only records the widths (unless the outer
        window already grew/shrank after ``create_workspace``, in which case
        saved widths are re-applied). If reading tmux metadata fails during
        startup, nothing is latched so the next tick retries cleanly.
        """
        if self.layout_path is None:
            return
        width, _rows = self._size()
        if (
            self._pane_width is not None
            and self._window_width is not None
            and self._pane_width == width
            and not self._resized
        ):
            return
        try:
            meta = read_workspace_meta(self._tmux_client())
            window_w = current_window_width(self._tmux_client(), meta=meta)
        except (TmuxError, ValueError, OSError):
            return
        previous, known = self._pane_width, self._window_width
        self._pane_width = width
        self._window_width = window_w
        if meta.layout == LAYOUT_BOTTOM:
            # Only the sidebar's border moves sideways, so a drag of it is kept; then the sidebar and the strip's height are re-fixed.
            if previous is not None and known == window_w and previous != width:
                try:
                    save_current_tmux_widths(self._tmux_client(), self.layout_path, meta=meta, window_w=window_w)
                except (TmuxError, ValueError, OSError):
                    pass
            try:
                applied = apply_saved_tmux_widths(self._tmux_client(), self.layout_path, meta=meta, window_w=window_w)
            except (TmuxError, ValueError, OSError):
                return
            if applied is not None:
                self._pane_width = applied[0] if self.mode == "left" else applied[2]
            return
        if (meta.win_w is not None and window_w != meta.win_w) or (known is not None and window_w != known):
            try:
                applied = apply_saved_tmux_widths(
                    self._tmux_client(), self.layout_path, meta=meta, window_w=window_w
                )
            except (TmuxError, ValueError, OSError):
                return
            if applied is not None:
                self._pane_width = applied[0] if self.mode == "left" else applied[2]
            return
        if previous is None or known is None or previous == width:
            return
        try:
            save_current_tmux_widths(self._tmux_client(), self.layout_path, meta=meta, window_w=window_w)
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
        return self.mode if self.mode in ("left", "right", "center") else None

    def _handle_mouse(self, event: MouseEvent) -> None:
        state = self.state
        cols, rows = self._size()
        hit = hit_test(state, cols, rows, event.col - 1, event.row - 1, pane=self._pane())
        if event.is_wheel_up or event.is_wheel_down:
            self._wheel(hit.kind, hit.index, -1 if event.is_wheel_up else 1)
            return
        if not event.is_left_press:
            return
        if hit.kind == "settings":
            self._open_settings()
            return
        if hit.kind == "terminal":
            self._toggle_terminal()
            return
        if state.dropdown_open:
            if hit.kind == "dropdown":
                self._activate_dropdown_entry(hit.index)
                return
            if hit.kind == "dropdown_search":
                state.workspace_search = True  # a click on the search row starts typing, as ``/`` does
                return
            if hit.kind == "dropdown_add":
                self._open_add_box()  # the [+ Add] button, as ``a`` does
                return
            if hit.kind == "dropdown_edge":
                return  # the box's edges and the add box keep it open
            # The row that opened the box closes it; the other selector's row switches to it. Any other click closes
            # the box and then acts as usual: a conversation row selects, the centre pane takes focus.
            same = hit.kind == ("agents" if state.dropdown_mode == "agents" else "button")
            self._close_dropdown()
            if same:
                return
        if hit.kind == "collapse_left":
            self._toggle_side("left")
            return
        if hit.kind == "collapse_right":
            self._toggle_side("right")
            return
        if self.mode == "center":
            if hit.kind == "resume":
                self._resume_viewed()
            elif hit.kind == "center":
                state.focus = "center"
            return
        if self.mode == "right":
            if hit.kind == "right_refresh":
                self._refresh_now()
            elif hit.kind == "right":
                state.focus = "right"
            return
        if hit.kind == "top":
            self._refresh_now()
        elif hit.kind == "button":
            self._open_dropdown()
        elif hit.kind == "agents":
            self._open_agents()
        elif hit.kind == "new_provider_cycle":
            state.focus = "list"  # the selector only rotates; it never starts a session
            self._cycle_new_provider()
        elif hit.kind == "item_marker":
            state.focus = "list"
            self._last_click = None  # a marker click is not the first half of a double click on the title
            self._pending_view = None  # and it neither shows nor resumes anything
            self._toggle_pin(visible_items(state)[hit.index])
        elif hit.kind == "item":
            self._click_item(hit.index)
        elif hit.kind in ("list_header", "list_blank", "list_bar"):  # the scrollbar has no action: a click only takes focus
            state.focus = "list"
        elif hit.kind == "center":
            state.focus = "center"
        elif hit.kind == "right_refresh":
            state.focus = "right"
            self._refresh_now()
        elif hit.kind == "right":
            state.focus = "right"

    def _click_item(self, index: int) -> None:
        state = self.state
        state.focus = "list"
        state.list_follow = True
        state.selected = index
        state.transcript_scroll = 0
        if self.mode == "left" and index == 0:
            # In the tmux sidebar the [+ New Conversation] button launches on a single click.
            self._last_click = None
            self._activate(None)
            return
        if self.mode == "left" and self._viewer_desk():
            self._click_viewed_item(index)
            return
        now = time.monotonic()
        previous = self._last_click
        self._last_click = (now, index)
        if previous is not None and previous[1] == index and now - previous[0] <= DOUBLE_CLICK_SECONDS:
            self._last_click = None
            self._activate(visible_items(state)[index])

    def _wheel(self, kind: str, index: int, step: int) -> None:
        state = self.state
        if state.dropdown_open and state.dropdown_mode != "add" and kind in ("dropdown", "dropdown_search", "dropdown_edge"):
            self._scroll_dropdown(step)
            return
        if kind == "center":
            self._scroll_transcript(-step * WHEEL_LINES)
        elif kind in ("item", "item_marker", "list_header", "list_blank", "list_bar", "button", "agents") and self.mode != "right":
            self._scroll_list(step)

    # ----- launching -------------------------------------------------------

    def _new_session_argv(self, session_id: str | None, provider: Provider | None = None) -> list[str]:
        """Full argv for a new session; a provider with its own session id starts it under ``session_id``."""
        return (self.provider if provider is None else provider).new_argv(session_id)

    def _activate(self, item: ConversationSummary | None, provider: str | None = None) -> None:
        """Resume ``item`` with its own provider, or start a new session of ``provider`` (the desk's default when None)."""
        if item is None and provider is None and self.state.desk_providers:
            provider = self.state.new_provider or None  # the New row starts with the default as it is now, not at startup
        self._pending_view = None  # a view not shown yet must not replace what starts now
        if self.mode == "left" and self.bridge is not None:
            if item is not None and self._viewer_desk():
                self._resume_item(item)  # viewer desks: Enter resumes, as a double click does
                return
            self._switch_center(item, provider)
            return
        if item is None:
            launcher = self._provider_of(provider)
            session_id = new_session_id(launcher)  # None for agy: refresh_data() names it once it is listed
            workspace = target_workspace(self.state)
            self._current = session_id
            self._current_prov = launcher.name
            self._new_pending = True
            self._launch_state = ActiveState(
                workspace_path=workspace,
                launched_at=now_iso(),
                known_ids=tuple(conv.conversation_id for conv in self.state.conversations),
                provider=launcher.name,
            )
            self._run_for(launcher, _after_command(self._new_session_argv(session_id, launcher)), workspace)
        else:
            owner = self._provider_for(item)
            self._current = item.conversation_id
            self._current_prov = owner.name
            self._new_pending = False
            self._run_for(owner, _after_command(owner.resume_argv(item.conversation_id)), item.workspace_path)

    def _run_for(self, launcher: Provider, args: list[str], workspace: str) -> None:
        """Run ``launcher``'s CLI inline. The desk's own provider needs no argument, as before."""
        if launcher is self.provider:
            self._run_agy(args, workspace)
        else:
            self._run_agy(args, workspace, provider=launcher)

    def _switch_center(self, item: ConversationSummary | None, provider: str | None = None) -> None:
        state = self.state
        known = [conv.conversation_id for conv in state.conversations]
        self._set_bridge_query(item)
        try:
            if provider is None:
                self.bridge.switch(item, target_workspace(state), known)  # type: ignore[union-attr]
            else:
                self.bridge.switch(item, target_workspace(state), known, provider=provider)  # type: ignore[union-attr]
        except (OSError, RuntimeError) as exc:
            self._notify(f"switch failed: {exc}")
            return
        self._new_pending = item is None  # the bridge names a fresh session; its id is read back from the state file
        title = item.title if item is not None else self._names.new_title
        self._notify(f"centre pane: {title}")

    def _run_agy(self, args: list[str], workspace: str, provider: Provider | None = None) -> None:
        """Run a provider's CLI (the desk's own when None) with ``args`` in the foreground, with the terminal restored, then resume the TUI."""
        launcher = self.provider if provider is None else provider
        cwd = existing_dir(workspace)
        env = launcher.child_env()
        error = ""
        self._leave_screen()
        if sys.stdout.isatty():
            # Clear what the last inline run left behind so repeated runs do not stack on the main buffer.
            sys.stdout.write("\x1b[2J\x1b[H")
            sys.stdout.flush()
        try:
            subprocess.run([launcher.command, *args], cwd=cwd, env=env, check=False)
        except FileNotFoundError:
            error = f"{launcher.name} not found in PATH"
        except OSError as exc:
            error = f"{launcher.name} failed to start: {exc.strerror or exc}"
        except KeyboardInterrupt:
            pass
        finally:
            self._enter_screen()
        self.refresh_data()
        if error:
            self._notify(error)

    def _open_window(self) -> None:
        """Open the same provider session in a detached xfce4-terminal window."""
        if not shutil.which("xfce4-terminal") or not os.environ.get("DISPLAY"):
            self._notify("o needs xfce4-terminal and $DISPLAY (run inside Termux:X11)")
            return
        item = selected_item(self.state)
        if item is None:
            launcher = self._provider_of(self.state.new_provider)
            args = _after_command(self._new_session_argv(new_session_id(launcher), launcher))
            workspace, title = target_workspace(self.state), "new session"
        else:
            launcher = self._provider_for(item)
            args = _after_command(launcher.resume_argv(item.conversation_id))
            workspace, title = item.workspace_path, item.title
        cwd = existing_dir(workspace)
        command = [
            "xfce4-terminal",
            "--disable-server",
            f"--working-directory={cwd}",
            f"--title={launcher.name}: {title}",
            "-x",
            launcher.command,
            *args,
        ]
        try:
            subprocess.Popen(
                command,
                cwd=cwd,
                env=launcher.child_env(),
                stdin=DEVNULL,
                stdout=DEVNULL,
                stderr=DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            self._notify(f"could not open window: {exc.strerror or exc}")
            return
        self._notify(f"opened {launcher.name} in a new window ({Path(cwd).name})")

    def _notify(self, text: str, seconds: float = NOTICE_SECONDS) -> None:
        self.state.message = text
        self._notice_until = time.monotonic() + seconds

    # ----- quota refresh ---------------------------------------------------

    def _refresh_now(self) -> None:
        """``r`` and the refresh row: re-read the files at once, then ask the CLIs for the current quota in the background."""
        self.refresh_data()
        self._start_quota()

    def _start_quota(self) -> None:
        """Start a quota refresh for this desk's providers, unless one is running or they were called too recently.

        The result arrives in ``_poll_quota``; nothing waits here.
        """
        self._poll_quota()  # a job that has just finished is shown before a new one starts
        if self._quota_job is not None:
            self._notify("quota refresh already running", QUOTA_NOTICE_SECONDS)
            return
        due, waiting = plan_quota(list(self.providers.values()), time.time())
        if not due:
            self._notify(quota_notice(waiting), QUOTA_NOTICE_SECONDS)
            return
        self._quota_job = QuotaJob(due, on_done=self._wake_loop)
        self._quota_job.start()
        self._notify("refreshing quota…", float("inf"))  # until the result replaces it

    def _poll_quota(self) -> None:
        """Show the result of a background quota refresh once every provider has answered, then reload the quotas."""
        job = self._quota_job
        if job is None or not job.done:
            return
        self._quota_job = None
        reload_quotas(self.state, self.provider, self.providers)
        self._notify(quota_notice(job.outcomes()), QUOTA_NOTICE_SECONDS)

    def _poll_quota_file(self) -> None:
        """Another pane or desk, or the CLI's statusLine hook, may have rewritten a quota cache: reload when one changed.

        A stat per second, so the Right pane shows a refresh started from another pane without waiting for its own timer.
        """
        stamp = _quota_files_stamp(self.providers)
        previous, self._quota_stamp = self._quota_stamp, stamp
        if previous is not None and stamp != previous:
            reload_quotas(self.state, self.provider, self.providers)
