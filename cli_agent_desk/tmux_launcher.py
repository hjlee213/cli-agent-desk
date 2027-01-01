"""Single-window tmux workspace: Left sidebar | centre agent session | Right context monitor.

Everything runs on a private tmux socket (``tmux -L <socket>``, one per provider), so other tmux
sessions are never touched and ``~/.tmux.conf`` is never modified. The private server does read it
when it starts, because no ``-f`` is passed.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from .active_state import ActiveState, now_iso, read_active_state, write_active_state
from .data import ConversationSummary, existing_dir, merge_conversations
from .desk import BRAND_ACCENT, LAYOUT_BOTTOM, LAYOUT_COLUMNS, DeskProfile, desk_labels
from .folder_browser import FOLDER_POPUP_SIZE
from .input_box import input_box_empty
from .layout_store import SavedLayout, clear_layout, read_layout, with_tool_width, with_widths, write_layout
from .pins import load_pins, pins_path
from .providers import DEFAULT_PROVIDER, Provider, get_provider
from .providers.agy import AGY_TMUX
from .providers.base import RUN_IDLE, LiveSession, TmuxNames, new_session_id
from .shortcuts import CENTER, CLI, LEFT, RIGHT
from .ui import BOTTOM_ONE_ROW_COLS, RESIZE_STEP

# Module aliases of the agy names, kept for callers and tests. Code that has a Tmux uses ``tmux.names`` instead.

TMUX_SOCKET = AGY_TMUX.socket


SESSION_NAME = AGY_TMUX.session


LEFT_PCT = 26


RIGHT_PCT = 26


SIDE_MIN = 24


CENTER_MIN = 20


MIN_COLUMNS = 2 * SIDE_MIN + CENTER_MIN + 2  # two separator columns


BOTTOM_LEFT_PCT = 30  # bottom layout: the sidebar's default share of the top row, which no longer has a context column


BOTTOM_MIN_COLUMNS = SIDE_MIN + CENTER_MIN + 1  # sidebar, one separator, centre


BOTTOM_ROWS = 2  # rows of the bottom pane (conversation, quota) when the window is tall enough and too narrow for one


BOTTOM_ROWS_FROM = 16  # window rows from which the bottom pane has BOTTOM_ROWS; a shorter window (touch keyboard up) gets one


NEW_TITLE = AGY_TMUX.new_title


IDLE_TTL_MINUTES = 5.0  # a parked conversation idle this long is reclaimed; 0 turns the age rule off


IDLE_CAP = 4  # parked idle conversations kept beyond the centre; the longest idle go first


AUTO_EXIT_SECONDS = 300.0  # Auto exit: the desk stops after this long with no live conversation pane and no client input


PROC_ROOT = Path("/proc")


Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


RESIZE_DIRECTIONS = ("L", "R", "U", "D")


SIDE_PANES = ("left", "right")


VIEWER_ROLE = "viewer"  # role option of the transcript viewer pane: it runs no conversation, so it is never reclaimed


VIEWER_WINDOW = "viewer"  # name of the hidden window the viewer sits in while a CLI holds the centre


TOOL_ROLE = "tool"  # role option of a shell panel pane: never a conversation, never reclaimed


TOOL_WINDOW = "hidden-tool"  # name of the hidden window a closed shell panel waits in, alive


TOOL_KEY = "F8"  # shows or hides the shell panel (the [>_] button runs the same toggle)


TOOL_MIN = 50  # the tool panel's share of the room beside the centre: at least this, or half the room when that is less


TOOL_MAX = 100  # and at most this
TOOL_CENTRE_KEEP = 100  # bottom layout: columns the centre keeps before the shell panel takes the rest


COPY_MODE_TABLES = ("copy-mode", "copy-mode-vi")


WHEEL_SCROLL_LINES = 3


TOUCH_SCROLL_KEYS = ("F6", "M-3")


CENTER_SCROLLBAR_STYLE = "bg=themedarkgrey,fg=themelightgrey,width=2,pad=0"


SCROLLBAR_TIMEOUT_MS = "2000"


STATUS_HINT = "F2/M-1 Sidebar · F3/M-2 Context · F4/M-0 Zen · C-b d Detach"


SHORTCUTS_POPUP_SIZE = ("90%", "90%")  # the F1 help: a share of the window, so it fits a narrow screen (shortcuts.py scrolls it)
# Root-table keys (no prefix) and status-bar clicks that drive toggle_pane.


TOGGLE_BINDINGS = (
    ("F2", "left"),
    ("M-1", "left"),
    ("F3", "right"),
    ("M-2", "right"),
    ("F4", "zen"),
    ("M-0", "zen"),
    ("MouseDown1StatusLeft", "left"),
    ("MouseDown1StatusRight", "right"),
)


class TmuxError(RuntimeError):
    pass


@dataclass(frozen=True)


class WorkspacePanes:
    left: str
    center: str
    right: str


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def self_command(provider: Provider | None = None, profile: DeskProfile | None = None) -> list[str]:
    """Interpreter plus the desk's bin wrapper (desk-agy's when it has none), so pane commands do not depend on the caller's cwd."""
    bin_dir = project_root() / "bin"
    name = profile.bin_name if profile is not None else (provider.bin_name if provider is not None else "desk-agy")
    wrapper = bin_dir / name
    if not wrapper.exists():
        wrapper = bin_dir / "desk-agy"
    return [sys.executable, str(wrapper)]


def _provider_flags(provider: Provider, multi: bool = False, explicit: bool = False) -> list[str]:
    """``--provider NAME`` for a pane command.

    ``explicit`` always names the provider: the centre runner always does, and the sidebar of a multi-provider
    desk does, because it starts new sessions with it. Otherwise a single-provider desk names it unless it is
    the default (a re-run launcher would fall back to agy's wrapper default), and a multi-provider desk names
    nothing, since its wrapper default is not the agent.
    """
    if explicit:
        return ["--provider", provider.name]
    if multi:
        return []
    return [] if provider.name == DEFAULT_PROVIDER else ["--provider", provider.name]


def _socket_flags(names: TmuxNames, socket: str | None) -> list[str]:
    """``--tmux-socket`` only for a socket other than the desk's own."""
    return [] if socket is None or socket == names.socket else ["--tmux-socket", socket]


def _format_literal(text: str) -> str:
    """``text`` for a tmux argument that tmux format-expands: ``-c`` start directories, ``-n`` window names and run-shell
    commands. Each ``#`` is doubled, so ``#(cmd)`` and ``#{...}`` in a folder name or a path stay literal.

    Not for a positional shell command (new-window, split-window, respawn-pane, display-popup) nor for an option value:
    tmux does not expand those, so the doubled ``##`` would reach the shell.
    """
    return text.replace("#", "##")


def pane_shell_command(
    args: Sequence[str],
    provider: Provider | None = None,
    socket: str | None = None,
    profile: DeskProfile | None = None,
    explicit_provider: bool = False,
) -> str:
    """Shell string for ``tmux split-window`` / ``respawn-pane``; marks the pane as tmux-owned.

    The provider and socket are named in the argv, not left to the environment: the tmux server
    outlives the process that started it, so the pane cannot rely on that process's defaults.
    ``profile`` (the desk) supplies the wrapper, the tmux names and whether the desk is multi-provider;
    without it the provider's own names are used.
    """
    provider = get_provider() if provider is None else provider
    names = profile.tmux if profile is not None else provider.tmux
    multi = profile is not None and profile.multi
    layout = [] if profile is None else ["--layout", profile.layout]  # the workspace's layout, fixed until its next start
    return shlex.join(["env", f"{names.in_tmux_env}=1", *self_command(provider, profile), *args, *layout,
                       *_provider_flags(provider, multi=multi, explicit=explicit_provider), *_socket_flags(names, socket)])


def open_folder_browser(
    tmux: Tmux,
    provider: Provider,
    profile: DeskProfile | None = None,
    start: str | None = None,
    workspaces_path: Path | None = None,
) -> None:
    """Open the folder browser (``--folder-browser``) in a tmux popup over the desk, as the settings screen is opened.

    ``start`` is the folder it opens at when that is a folder, else HOME. ``workspaces_path`` is the workspaces.json
    it adds to (the desk's own when None). The call returns when the popup closes, so the caller can refresh then.
    Raises ``TmuxError`` or ``OSError``, as ``Tmux.run`` does.
    """
    args = ["--folder-browser", start or ""]
    if workspaces_path is not None:
        args += ["--workspaces-file", str(workspaces_path)]
    command = pane_shell_command(args, provider=provider, socket=tmux.socket, profile=profile)
    cols, rows = FOLDER_POPUP_SIZE
    tmux.run("display-popup", "-E", "-w", str(cols), "-h", str(rows), "-T", " Add workspace ", command)


def _with_layout_file(args: list[str], layout_path: Path | None) -> list[str]:
    """Add ``--layout-file`` so a pane's border drags and key resizes reach the saved layout."""
    if layout_path is None:
        return args
    return [*args, "--layout-file", str(layout_path)]


def _with_workspaces_file(args: list[str], workspaces_path: Path | None) -> list[str]:
    """Add ``--workspaces-file`` so the sidebar shares the saved added/hidden workspaces."""
    if workspaces_path is None:
        return args
    return [*args, "--workspaces-file", str(workspaces_path)]


def _interval_args(interval: float | None) -> list[str]:
    """``--interval`` only when a value was named; None leaves the pane to its saved setting."""
    return [] if interval is None else ["--interval", f"{interval:g}"]


def sidebar_args(
    state_path: Path,
    center_pane: str,
    interval: float | None,
    layout_path: Path | None = None,
    workspaces_path: Path | None = None,
    idle_cap: int | None = None,
) -> list[str]:
    args = ["--pane", "left", "--state-file", str(state_path), "--center-pane", center_pane,
            *_interval_args(interval)]
    if idle_cap is not None:
        args += ["--idle-cap", str(idle_cap)]
    return _with_workspaces_file(_with_layout_file(args, layout_path), workspaces_path)


def right_args(
    state_path: Path,
    interval: float | None,
    layout_path: Path | None = None,
    idle_ttl: float | None = None,
    idle_cap: int | None = None,
) -> list[str]:
    args = ["--pane", "right", "--state-file", str(state_path), *_interval_args(interval)]
    if idle_ttl is not None:
        args += ["--idle-ttl", f"{idle_ttl:g}"]
    if idle_cap is not None:
        args += ["--idle-cap", str(idle_cap)]
    return _with_layout_file(args, layout_path)


def center_args(conv_id: str | None, cwd: str, back_to_viewer: bool = False) -> list[str]:
    args = ["--center-runner"]
    if conv_id:
        args += ["--conv", conv_id]
    if back_to_viewer:  # a viewer desk: when the CLI exits, the viewer takes the centre back and the runner ends
        args.append("--back-to-viewer")
    return [*args, "--cwd", cwd]


def center_command(
    conv_id: str | None,
    cwd: str,
    provider: Provider | None = None,
    socket: str | None = None,
    profile: DeskProfile | None = None,
) -> str:
    """Centre pane command. It always names the provider it runs, so no desk falls back to its default agent."""
    back = profile is not None and profile.viewer
    return pane_shell_command(center_args(conv_id, cwd, back_to_viewer=back), provider=provider, socket=socket,
                              profile=profile, explicit_provider=True)


def viewer_command(
    state_path: Path,
    interval: float | None,
    layout_path: Path | None,
    provider: Provider | None = None,
    socket: str | None = None,
    profile: DeskProfile | None = None,
    idle_cap: int | None = None,
    provider_given: bool = True,
) -> str:
    """Command of the transcript viewer pane (``--pane center``): it shows the conversation the state file names.

    ``provider`` is the provider a new conversation from the viewer starts (the desk's primary one), named only when
    ``provider_given``; ``interval`` and ``idle_cap`` are named only when not None (see ``_interval_args``).
    """
    args = ["--pane", "center", "--state-file", str(state_path), *_interval_args(interval)]
    if idle_cap is not None:
        args += ["--idle-cap", str(idle_cap)]
    return pane_shell_command(_with_layout_file(args, layout_path), provider=provider, socket=socket, profile=profile,
                              explicit_provider=profile is not None and profile.multi and provider_given)


def layout_widths(cols: int, saved: SavedLayout | None = None) -> tuple[int, int, int]:
    """Left, centre and right pane widths; separators take one column each.

    Saved widths replace the default proportions. If they would squeeze the
    centre below ``CENTER_MIN``, the wider side gives up columns one at a time
    until everything fits, and no side drops below ``SIDE_MIN``.
    """
    if cols < MIN_COLUMNS:
        raise ValueError(f"terminal too narrow for three panes: {cols} columns (need {MIN_COLUMNS})")
    left = max(SIDE_MIN, cols * LEFT_PCT // 100)
    right = max(SIDE_MIN, cols * RIGHT_PCT // 100)
    if saved is not None:
        if saved.left_width is not None:
            left = max(SIDE_MIN, saved.left_width)
        if saved.right_width is not None:
            right = max(SIDE_MIN, saved.right_width)
    budget = cols - 2 - CENTER_MIN  # what the two side panes may use together
    while left + right > budget:
        if left >= right and left > SIDE_MIN:
            left -= 1
        elif right > SIDE_MIN:
            right -= 1
        else:
            left -= 1  # both at the minimum: cannot happen once cols >= MIN_COLUMNS
    center = cols - left - right - 2
    return left, center, right


def bottom_layout_widths(cols: int, saved: SavedLayout | None = None) -> tuple[int, int]:
    """Sidebar and centre widths of the bottom layout, one separator column apart. A saved sidebar width replaces the default."""
    if cols < BOTTOM_MIN_COLUMNS:
        raise ValueError(f"terminal too narrow for two panes: {cols} columns (need {BOTTOM_MIN_COLUMNS})")
    left = max(SIDE_MIN, cols * BOTTOM_LEFT_PCT // 100)
    if saved is not None and saved.left_width is not None:
        left = max(SIDE_MIN, saved.left_width)
    left = min(left, cols - 1 - CENTER_MIN)  # the centre keeps its minimum
    return left, cols - left - 1


def bottom_height(window_rows: int, window_cols: int) -> int:
    """Rows of the bottom pane: one when the window is wide enough to hold everything in a row, or too short for two."""
    return BOTTOM_ROWS if window_rows >= BOTTOM_ROWS_FROM and window_cols < BOTTOM_ONE_ROW_COLS else 1


def _default_runner(argv: list[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(argv, capture_output=True, text=True, check=False)


class Tmux:
    """Thin wrapper that always addresses one private tmux socket: ``names.socket`` unless ``socket`` is given."""

    def __init__(
        self,
        runner: Runner | None = None,
        socket: str | None = None,
        names: TmuxNames = AGY_TMUX,
    ) -> None:
        self.names = names
        self.socket = names.socket if socket is None else socket
        self._runner = runner or _default_runner

    def argv(self, *args: str) -> list[str]:
        return ["tmux", "-L", self.socket, *args]

    def run(self, *args: str, raw: bool = False) -> str:
        """Run one tmux command and return its stdout.

        Whitespace is stripped unless ``raw``; then only the final newline goes, so
        tab-separated fields keep their empty edges.
        """
        proc = self._runner(self.argv(*args))
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip() or f"exit {proc.returncode}"
            raise TmuxError(f"tmux {args[0]} failed: {detail}")
        out = proc.stdout or ""
        return out.rstrip("\n") if raw else out.strip()

    def has_session(self, name: str | None = None) -> bool:
        name = self.names.session if name is None else name
        return self._runner(self.argv("has-session", "-t", name)).returncode == 0

    def kill_server(self) -> bool:
        """Stop the private tmux server; returns True if it was running, False if already stopped."""
        proc = self._runner(self.argv("kill-server"))
        if proc.returncode == 0:
            return True
        detail = (proc.stderr or "").strip()
        lowered = detail.lower()
        if not detail or "no server running" in lowered or "no such file" in lowered or "error connecting" in lowered:
            return False
        raise TmuxError(f"tmux kill-server failed: {detail}")

    def resize_pane(self, pane_id: str, direction: str, amount: int = RESIZE_STEP) -> None:
        """Grow or shrink ``pane_id`` by ``amount`` columns/rows: ``direction`` is L, R, U or D."""
        flag = direction.lstrip("-").upper()
        if flag not in RESIZE_DIRECTIONS:
            raise ValueError(f"unknown resize direction: {direction!r}")
        if amount < 1:
            raise ValueError("resize amount must be at least 1")
        self.run("resize-pane", "-t", pane_id, f"-{flag}", str(amount))


def reset_pane_widths(
    tmux: Tmux,
    total_cols: int | None = None,
    session: str | None = None,
    layout_path: Path | None = None,
) -> tuple[int, int, int]:
    """Set the three panes back to the default 26% / 48% / 26% widths; returns the new widths.

    Panes are matched by left edge, so the sidebar, centre and monitor are resized
    whatever their pane ids are. Left and right are set first so the centre
    absorbs the remainder and lands exactly on its target width. A given
    ``layout_path`` is cleared too, so the defaults stick on the next launch.
    With the shell panel shown in the columns layout, the shell takes the right side at the default width. A collapsed side
    pane keeps the default for when it returns and is not resized.
    """
    session = tmux.names.session if session is None else session
    if _session_option(tmux, tmux.names.opt("layout")) == LAYOUT_BOTTOM:
        return _reset_bottom_widths(tmux, total_cols, layout_path)
    win = _session_option(tmux, tmux.names.opt("win"))
    if win:
        meta = read_workspace_meta(tmux)
        window_w = _window_width(tmux, meta.window) if total_cols is None else total_cols
        left_w, _centre_w, right_w = layout_widths(window_w)
        panes = _window_panes(tmux, meta.window)
        shell = bool(_tool_pane_in(tmux, meta.window))
        widths = {"right": right_w}
        tmux.run("set-option", "-t", session, tmux.names.opt("right_w"), str(right_w))
        if meta.pane("left") in panes:
            widths["left"] = left_w
        else:  # collapsed: the default is kept for when it returns
            tmux.run("set-option", "-t", session, tmux.names.opt("left_w"), str(left_w))
        if not shell and meta.pane("right") not in panes:  # a collapsed context pane is not resized either
            del widths["right"]
        centre_w = _settle(tmux, meta, widths, window_w)
        if layout_path is not None:
            clear_layout(layout_path)
        return left_w, centre_w, right_w
    panes = []
    for line in tmux.run("list-panes", "-t", session, "-F", "#{pane_id} #{pane_left}").splitlines():
        pane_id, left = line.split()
        panes.append((int(left), pane_id))
    if len(panes) != 3:
        raise TmuxError(f"expected 3 panes in {session}, found {len(panes)}")
    panes.sort()
    if total_cols is None:
        total_cols = int(tmux.run("display-message", "-p", "-t", session, "#{window_width}"))
    left_w, centre_w, right_w = layout_widths(total_cols)
    left_id, centre_id, right_id = (pane_id for _left, pane_id in panes)
    tmux.run("resize-pane", "-t", left_id, "-x", str(left_w))
    tmux.run("resize-pane", "-t", right_id, "-x", str(right_w))
    tmux.run("resize-pane", "-t", centre_id, "-x", str(centre_w))
    if layout_path is not None:
        clear_layout(layout_path)
    return left_w, centre_w, right_w


def _reset_bottom_widths(tmux: Tmux, total_cols: int | None, layout_path: Path | None) -> tuple[int, int, int]:
    """Bottom layout of ``reset_pane_widths``: default sidebar width and bottom height. Returns (sidebar, centre, window width)."""
    meta = read_workspace_meta(tmux)
    window_w = _window_width(tmux, meta.window) if total_cols is None else total_cols
    left_w, centre_w = bottom_layout_widths(window_w)
    if layout_path is not None:
        clear_layout(layout_path)
        tmux.run("set-option", "-u", "-t", tmux.names.session, tmux.names.opt("tool_w"))
    if _tool_pane_in(tmux, meta.window):
        centre_w = _settle(tmux, meta, {"left": left_w, "right": bottom_height(_window_height(tmux, meta.window), window_w)}, window_w)
        return left_w, centre_w, window_w
    tmux.run("resize-pane", "-t", meta.left, "-x", str(left_w))
    tmux.run("resize-pane", "-t", meta.right, "-y", str(bottom_height(_window_height(tmux, meta.window), _window_width(tmux, meta.window))))
    tmux.run("resize-pane", "-t", meta.center, "-x", str(centre_w))
    return left_w, centre_w, window_w


def save_current_tmux_widths(
    tmux: Tmux,
    layout_path: Path | None,
    meta: WorkspaceMeta | None = None,
    window_w: int | None = None,
) -> bool:
    """Persist the side-pane widths currently on screen; returns True when they were saved.

    Nothing is written unless the side panes are all in the main window (a collapsed side pane has no width worth
    keeping) and the terminal is wide enough for the layout. With the shell panel holding the right side (columns layout),
    the shell's width is the context pane's: it is saved as the right width and kept as the ``right_w`` option, so closing
    the panel brings the context pane back at that width. Standalone deltas already stored are preserved.
    """
    if layout_path is None:
        return False
    meta = meta or read_workspace_meta(tmux)
    panes = _window_panes(tmux, meta.window)
    shell = _shell_on_right(tmux, meta, panes)
    right = shell or meta.right
    if not {meta.left, meta.center, right} <= panes.keys():
        return False
    window_w = _window_width(tmux, meta.window) if window_w is None else window_w
    left_w = panes[meta.left].width
    existing = read_layout(layout_path)
    # A panel is only saved when the sidebar did not move in this save: when it did, tmux may have taken the panel's columns.
    if meta.layout == LAYOUT_BOTTOM:
        if window_w < BOTTOM_MIN_COLUMNS:
            return False
        tool = _tool_pane_in(tmux, meta.window)
        tool_w = panes[tool].width if tool in panes else None
        previous_left = existing.left_width if existing.left_width is not None else bottom_layout_widths(window_w)[0]
        if tool_w is not None and (left_w != previous_left or tool_w == tool_panel_width(window_w - left_w - 2, _tool_wanted(tmux))):
            tool_w = None  # the sidebar moved, or the panel is only fitted to a narrow window: the saved width stands
        elif tool_w is not None:
            tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("tool_w"), str(tool_w))
        return _save_bottom_width(left_w, layout_path, window_w, tool_w)
    if window_w < MIN_COLUMNS:
        return False
    right_w = panes[right].width
    file_right = right_w
    if shell:  # the panel was dragged when it is not the width it was fitted to; a fitted one keeps the saved context width
        wanted = meta.right_w if meta.right_w is not None else right_w
        previous_left = existing.left_width if existing.left_width is not None else layout_widths(window_w)[0]
        if left_w != previous_left or right_w == _shell_width(window_w, left_w, wanted):
            file_right = existing.right_width
        else:
            tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("right_w"), str(right_w))
    centre_w = window_w - left_w - right_w - 2
    if not layout_path.exists() and layout_widths(window_w) == (left_w, centre_w, right_w):
        return False  # the defaults are already in force and nothing is saved: keep it that way
    if layout_path.exists() and (existing.left_width, existing.right_width) == (left_w, file_right):
        return False
    write_layout(with_widths(existing, left_w, file_right), layout_path)
    return True


def apply_saved_tmux_widths(
    tmux: Tmux,
    layout_path: Path | None,
    meta: WorkspaceMeta | None = None,
    window_w: int | None = None,
) -> tuple[int, int, int] | None:
    """Re-apply saved side-pane widths after an outer terminal resize; returns the new widths or None.

    With the shell panel holding the right side (columns layout) the left pane and the shell are fitted together: the shell
    takes the context pane's width, kept in the ``right_w`` option, and the centre the rest.
    """
    meta = meta or read_workspace_meta(tmux)
    panes = _window_panes(tmux, meta.window)
    shell = _shell_on_right(tmux, meta, panes)
    if not {meta.left, meta.center} <= panes.keys() or (not shell and meta.right not in panes):
        return None
    window_w = _window_width(tmux, meta.window) if window_w is None else window_w
    if meta.layout == LAYOUT_BOTTOM:
        return _apply_bottom_widths(tmux, layout_path, meta, window_w)
    if window_w < MIN_COLUMNS:
        return None
    saved = read_layout(layout_path) if layout_path is not None else SavedLayout()
    if saved.left_width is None and saved.right_width is None and not shell:
        if meta.win_w is not None and meta.win_w != window_w:
            tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("win_w"), str(window_w))
        return None
    if shell:
        left_w, _centre_w, right_w = layout_widths(window_w, SavedLayout(left_width=saved.left_width, right_width=meta.right_w))
        if meta.win_w != window_w:
            tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("win_w"), str(window_w))
        centre_w = _settle(tmux, meta, {"left": left_w, "right": right_w}, window_w)
        tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("left_w"), str(left_w))
        return left_w, centre_w, right_w
    left_w, centre_w, right_w = layout_widths(window_w, saved)
    if meta.win_w != window_w:
        tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("win_w"), str(window_w))
    if (panes[meta.left].width, panes[meta.right].width) == (left_w, right_w):
        return left_w, centre_w, right_w
    tmux.run("resize-pane", "-t", meta.left, "-x", str(left_w))
    tmux.run("resize-pane", "-t", meta.right, "-x", str(right_w))
    tmux.run("resize-pane", "-t", meta.center, "-x", str(centre_w))
    tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("left_w"), str(left_w))
    tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("right_w"), str(right_w))
    return left_w, centre_w, right_w


def _save_bottom_width(left_w: int, layout_path: Path | None, window_w: int, tool_w: int | None = None) -> bool:
    """Bottom layout of ``save_current_tmux_widths``: keep the sidebar width and, when given, the shell panel's width.
    The bottom height follows the window and is not kept."""
    if layout_path is None or window_w < BOTTOM_MIN_COLUMNS:
        return False
    existing = read_layout(layout_path)
    if not layout_path.exists() and bottom_layout_widths(window_w)[0] == left_w and tool_w is None:
        return False  # the defaults are already in force and nothing is saved: keep it that way
    tool = existing.tool_width if tool_w is None else tool_w
    if layout_path.exists() and (existing.left_width, existing.tool_width) == (left_w, tool):
        return False
    write_layout(with_tool_width(with_widths(existing, left_w, existing.right_width), tool), layout_path)
    return True


def _apply_bottom_widths(
    tmux: Tmux,
    layout_path: Path | None,
    meta: WorkspaceMeta,
    window_w: int,
) -> tuple[int, int, int] | None:
    """Bottom layout of ``apply_saved_tmux_widths``: the sidebar's width and the bottom strip's height are re-fixed.

    Returns (sidebar, centre, window width), the width of the bottom pane being the window's. With the shell panel shown
    beside the centre, ``_settle`` gives the centre and the panel their share.
    """
    if window_w < BOTTOM_MIN_COLUMNS:
        return None
    saved = read_layout(layout_path) if layout_path is not None else SavedLayout()
    left_w, centre_w = bottom_layout_widths(window_w, saved)
    bottom_h = bottom_height(_window_height(tmux, meta.window), window_w)
    if meta.win_w != window_w:
        tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("win_w"), str(window_w))
    if _tool_pane_in(tmux, meta.window):
        centre_w = _settle(tmux, meta, {"left": left_w, "right": bottom_h}, window_w)
    else:
        tmux.run("resize-pane", "-t", meta.left, "-x", str(left_w))
        tmux.run("resize-pane", "-t", meta.right, "-y", str(bottom_h))
        tmux.run("resize-pane", "-t", meta.center, "-x", str(centre_w))
    tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("left_w"), str(left_w))
    tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("right_w"), str(bottom_h))
    return left_w, centre_w, window_w


def current_window_width(tmux: Tmux, meta: WorkspaceMeta | None = None) -> int:
    """Columns in the workspace's main window, which follows the outer terminal size."""
    meta = meta or read_workspace_meta(tmux)
    return _window_width(tmux, meta.window)


@dataclass(frozen=True)


class WorkspaceMeta:
    window: str
    left: str
    center: str
    right: str
    left_w: int
    right_w: int  # the context pane's last size: columns, or rows in the bottom layout
    win_w: int | None = None
    layout: str = LAYOUT_COLUMNS  # sessions made before the option existed are columns

    def pane(self, side: str) -> str:
        return self.left if side == "left" else self.right

    def saved_width(self, side: str) -> int:
        return self.left_w if side == "left" else self.right_w


@dataclass(frozen=True)


class PaneInfo:
    width: int
    active: bool


def read_workspace_meta(tmux: Tmux) -> WorkspaceMeta:
    """All workspace options in one tmux call; an unset option is a clear error naming the first one missing."""
    opt = tmux.names.opt
    required = (opt("win"), opt("left"), opt("center"), opt("right"), opt("left_w"), opt("right_w"))
    optional = (opt("win_w"), opt("layout"))
    options = (*required, *optional)
    fmt = "\t".join("#{" + name + "}" for name in options)
    # raw keeps empty edge fields, which run() would otherwise strip and shift the rest.
    fields = tmux.run("display-message", "-p", "-t", tmux.names.session, fmt, raw=True).split("\t")
    values = dict(zip(options, fields + [""] * len(options)))
    for name in required:
        if not values[name]:
            raise TmuxError(f"workspace option {name} is not set; start the workspace with {tmux.names.bin_name}")
    raw_win_w = values[opt("win_w")]
    return WorkspaceMeta(
        window=values[opt("win")],
        left=values[opt("left")],
        center=values[opt("center")],
        right=values[opt("right")],
        left_w=int(values[opt("left_w")]),
        right_w=int(values[opt("right_w")]),
        win_w=int(raw_win_w) if raw_win_w.isdigit() else None,
        layout=values[opt("layout")] or LAYOUT_COLUMNS,
    )


def _window_panes(tmux: Tmux, window: str) -> dict[str, PaneInfo]:
    """Panes currently in the main window: pane id -> width and whether it is active."""
    panes: dict[str, PaneInfo] = {}
    for line in tmux.run("list-panes", "-t", window, "-F", "#{pane_id} #{pane_width} #{pane_active}").splitlines():
        pane_id, width, active = line.split()
        panes[pane_id] = PaneInfo(int(width), active == "1")
    return panes


def _window_width(tmux: Tmux, window: str) -> int:
    return int(tmux.run("display-message", "-p", "-t", window, "#{window_width}"))


def _window_height(tmux: Tmux, window: str) -> int:
    return int(tmux.run("display-message", "-p", "-t", window, "#{window_height}"))


def _fit_widths(window_w: int, wanted: dict[str, int], fixed: Sequence[str] = ()) -> dict[str, int]:
    """Side-pane widths that keep the centre at ``CENTER_MIN`` columns or more.

    ``fixed`` sides (already on screen) keep their width. The other sides take
    what is left, each clamped so later sides still get ``SIDE_MIN``.
    """
    sides = [side for side in SIDE_PANES if side in wanted]
    budget = window_w - len(sides) - CENTER_MIN
    fitted = {side: max(SIDE_MIN, wanted[side]) for side in sides if side in fixed}
    remaining = budget - sum(fitted.values())
    free = [side for side in sides if side not in fixed]
    for index, side in enumerate(free):
        owed = SIDE_MIN * (len(free) - index - 1)
        upper = max(SIDE_MIN, remaining - owed)
        fitted[side] = max(SIDE_MIN, min(wanted[side], upper))
        remaining -= fitted[side]
    return {side: fitted[side] for side in sides}


def _shell_width(window_w: int, left: int | None, wanted: int) -> int:
    """Columns of the shell panel that holds the right side in the columns layout: the context pane's width ``wanted``, fitted
    beside the left pane (which keeps its width) so the centre keeps ``CENTER_MIN`` columns."""
    sides = {"right": wanted} if left is None else {"left": left, "right": wanted}
    return _fit_widths(window_w, sides, fixed=("left",) if left is not None else ())["right"]


def tool_panel_width(shared: int, wanted: int | None = None) -> int:
    """Width of the tool panel in the bottom layout when the centre and the panel share ``shared`` columns (the border between
    them not counted).

    The centre keeps ``TOOL_CENTRE_KEEP`` columns when it can: the panel takes what is over that, but at least ``TOOL_MIN`` (or
    half the shared columns, when that is less) and at most ``TOOL_MAX``. On a narrow window the two split the columns.
    A ``wanted`` width (the user's drag, kept in the layout file) replaces that rule. It is kept as dragged until the centre
    would go below ``CENTER_MIN`` columns, the same limit the columns layout's shell uses; the saved value itself is not cut.
    """
    low = max(1, min(TOOL_MIN, shared // 2))
    if wanted is None:
        return min(TOOL_MAX, max(low, shared - TOOL_CENTRE_KEEP))
    return max(low, min(wanted, max(low, shared - CENTER_MIN)))


def _tool_wanted(tmux: Tmux) -> int | None:
    """Bottom layout: the shell panel's width the user dragged to (the ``tool_w`` option), or None for the rule."""
    value = _session_option(tmux, tmux.names.opt("tool_w"))
    return int(value) if value else None


def _record_tool_wanted(tmux: Tmux, saved: SavedLayout | None) -> None:
    """Set the ``tool_w`` option to the bottom layout's saved shell width, or unset it when none is saved."""
    if saved is None or saved.tool_width is None:
        tmux.run("set-option", "-u", "-t", tmux.names.session, tmux.names.opt("tool_w"))
    else:
        tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("tool_w"), str(saved.tool_width))


def _settle(tmux: Tmux, meta: WorkspaceMeta, widths: dict[str, int], window_w: int) -> int:
    """Give each visible side pane its width and the centre whatever remains; returns the centre's width.

    In the bottom layout the bottom pane's entry only says it is visible: its height comes from the window. With the shell
    panel shown it sits beside the centre. In the columns layout it takes the context pane's place, at the width ``widths``
    gives "right" (else the context pane's saved width), fitted by ``_shell_width``; the centre takes the rest. In the bottom
    layout it takes ``tool_panel_width`` of the top row's room beside the centre.
    """
    tool = _tool_pane_in(tmux, meta.window)
    left = widths.get("left")
    left_border = left + 1 if left is not None else 0
    if meta.layout == LAYOUT_BOTTOM:
        if left is not None:
            tmux.run("resize-pane", "-t", meta.left, "-x", str(left))
        if "right" in widths:
            tmux.run("resize-pane", "-t", meta.right, "-y", str(bottom_height(_window_height(tmux, meta.window), _window_width(tmux, meta.window))))
        centre = window_w - left_border
        if tool:
            shared = centre - 1  # the centre and the panel, the border between them not counted
            centre = shared - tool_panel_width(shared, _tool_wanted(tmux))
        tmux.run("resize-pane", "-t", meta.center, "-x", str(max(1, centre)))
        return max(1, centre)
    if tool:
        panel = _shell_width(window_w, left, widths.get("right", meta.right_w))
        if left is not None:
            # tmux gives a resize's difference to the pane on its right: the left pane first, then the centre takes the shell's share.
            tmux.run("resize-pane", "-t", meta.left, "-x", str(left))
        centre = window_w - left_border - panel - 1
        tmux.run("resize-pane", "-t", meta.center, "-x", str(max(1, centre)))
        return max(1, centre)
    for side in SIDE_PANES:
        if side in widths:
            tmux.run("resize-pane", "-t", meta.pane(side), "-x", str(widths[side]))
    centre = window_w - sum(widths.values()) - len(widths)
    tmux.run("resize-pane", "-t", meta.center, "-x", str(max(1, centre)))
    return max(1, centre)


def _tool_pane_in(tmux: Tmux, window: str) -> str:
    """Pane id of the tool panel shown in ``window``, or "" when none is shown."""
    for line in tmux.run("list-panes", "-t", window, "-F", "#{pane_id} #{" + tmux.names.opt("role") + "}").splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1] == TOOL_ROLE:
            return fields[0]
    return ""


def _tmux_quoted(text: str) -> str:
    """``text`` as one double-quoted tmux command argument: a backslash, a double quote and a ``$`` in it are escaped.

    tmux expands ``$NAME`` inside double quotes when it parses the command, so a ``$`` is written ``\\$``.
    """
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$") + '"'


def _collapse(tmux: Tmux, meta: WorkspaceMeta, side: str, panes: dict[str, PaneInfo], window_w: int) -> None:
    pane = meta.pane(side)
    width = panes[pane].width
    if not (meta.layout == LAYOUT_BOTTOM and side == "right"):  # the bottom height is not kept: it follows the window
        tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt(f"{side}_w"), str(width))
    if panes[pane].active:
        tmux.run("select-pane", "-t", meta.center)
    kept = {other: panes[meta.pane(other)].width for other in SIDE_PANES
            if other != side and meta.pane(other) in panes}
    # No -t: the break keeps the main window active, and -d keeps focus where it is.
    tmux.run("break-pane", "-d", "-s", pane, "-n", f"hidden-{side}")
    _settle(tmux, meta, kept, window_w)


def _expand_bottom(tmux: Tmux, meta: WorkspaceMeta, sides: list[str], panes: dict[str, PaneInfo], window_w: int) -> None:
    """Bottom layout of ``_expand``: the sidebar rejoins beside the centre, the bottom pane rejoins as a full-width strip."""
    widths = {side: panes[meta.pane(side)].width for side in SIDE_PANES if meta.pane(side) in panes}
    if "left" in sides:
        left_w = _fit_widths(window_w, {"left": meta.saved_width("left")})["left"]
        tmux.run("join-pane", "-d", "-h", "-b", "-t", meta.center, "-s", meta.left, "-l", str(left_w))
        widths["left"] = left_w
    if "right" in sides:
        # -f spans the whole window width, so the strip runs under the sidebar too; without it the sidebar would be cut short.
        tmux.run("join-pane", "-d", "-f", "-v", "-t", meta.center, "-s", meta.right,
                 "-l", str(bottom_height(_window_height(tmux, meta.window), _window_width(tmux, meta.window))))
        widths["right"] = 0  # presence only: _settle sets the height
    _settle(tmux, meta, widths, window_w)
    tmux.run("select-pane", "-t", meta.center)


def _expand(tmux: Tmux, meta: WorkspaceMeta, sides: list[str], panes: dict[str, PaneInfo], window_w: int) -> None:
    if meta.layout == LAYOUT_BOTTOM:
        return _expand_bottom(tmux, meta, sides, panes, window_w)
    visible = [side for side in SIDE_PANES if meta.pane(side) in panes and side not in sides]
    wanted = {side: meta.saved_width(side) for side in SIDE_PANES if side in sides}
    wanted.update({side: panes[meta.pane(side)].width for side in visible})  # on-screen panes keep their width
    widths = _fit_widths(window_w, {side: wanted[side] for side in SIDE_PANES if side in wanted}, fixed=visible)
    for side in sides:
        # -f spans the whole window height, so the side pane runs the full height of the centre column.
        argv = ["join-pane", "-d", "-f", "-h"]
        if side == "left":
            argv.append("-b")
        argv += ["-t", meta.center, "-s", meta.pane(side), "-l", str(widths[side])]
        tmux.run(*argv)
    _settle(tmux, meta, widths, window_w)
    tmux.run("select-pane", "-t", meta.center)


def toggle_pane(tmux: Tmux, target: str) -> None:
    """Collapse or expand the left/right side pane, or toggle both together with ``zen``.

    A collapsed pane is moved to a hidden window with ``break-pane`` rather than
    killed, so its process keeps running. Expanding joins it back beside the
    centre at its last width, clamped so the centre always keeps its minimum.
    ``zen`` collapses both side panes, or expands both when neither is shown.
    """
    if target not in (*SIDE_PANES, "zen"):
        raise ValueError(f"unknown pane target: {target!r}")
    meta = read_workspace_meta(tmux)
    panes = _window_panes(tmux, meta.window)
    window_w = _window_width(tmux, meta.window)
    if _tool_on_right(tmux, meta) and target in ("right", "zen"):
        # The shell panel holds the right side: F3 and the right button hide it and leave the context pane collapsed;
        # zen also collapses the left pane, as it collapses every visible side.
        if target == "zen" and meta.left in panes:
            _collapse(tmux, meta, "left", panes, window_w)
        hide_tool(tmux, restore=False)
        sync_collapsed_status(tmux, read_workspace_meta(tmux))
        return
    visible = [side for side in SIDE_PANES if meta.pane(side) in panes]
    if target == "zen":
        if visible:
            for side in visible:
                _collapse(tmux, meta, side, panes, window_w)
                panes = _window_panes(tmux, meta.window)
        else:
            _expand(tmux, meta, list(SIDE_PANES), panes, window_w)
    elif target in visible:
        _collapse(tmux, meta, target, panes, window_w)
    else:
        _expand(tmux, meta, [target], panes, window_w)
    sync_collapsed_status(tmux, meta)


def sync_collapsed_status(tmux: Tmux, meta: WorkspaceMeta | None = None) -> None:
    """Show the status bar with restore buttons while a side pane is hidden; hide it otherwise.

    ``meta`` is the workspace read the caller already has; it is only read here when not given.
    """
    if meta is None:
        meta = read_workspace_meta(tmux)
    panes = _window_panes(tmux, meta.window)
    left_hidden = meta.left not in panes
    right_hidden = meta.right not in panes
    if not left_hidden and not right_hidden:
        tmux.run("set-option", "-t", tmux.names.session, "status", "off")
        return
    tmux.run("set-option", "-t", tmux.names.session, "status", "on")
    left_text = "#[reverse] ◀ Sidebar #[noreverse] " if left_hidden else " [« Left] "
    if meta.layout == LAYOUT_BOTTOM:  # the context strip is underneath, so its buttons point down
        right_text = "#[reverse] Context ▲ #[noreverse]" if right_hidden else " [Context ▼] "
    else:
        right_text = "#[reverse] Context ▶ #[noreverse]" if right_hidden else " [Right »] "
    tmux.run("set-option", "-t", tmux.names.session, "status-left", left_text)
    tmux.run("set-option", "-t", tmux.names.session, "status-right", right_text)


# ---- tool panel ---------------------------------------------------------------------------------


def tool_folder(state_path: Path) -> str:
    """Folder a tool panel starts in: the folder of the conversation the centre shows, home when none is recorded."""
    state = read_active_state(state_path)
    return existing_dir(state.workspace_path if state is not None else "")


def shell_command() -> str:
    """The command a shell panel runs: the user's shell, else /bin/sh."""
    return shlex.quote(os.environ.get("SHELL") or "/bin/sh")


def _hidden_tool_panes(tmux: Tmux, folder: str) -> list[ConvPane]:
    """Live tool panes of ``folder`` that are not shown, most recently used first."""
    window = _session_option(tmux, tmux.names.opt("win"))
    panes = [pane for pane in _session_panes(tmux)
             if pane.tool and not pane.dead and pane.tool_dir == folder and pane.window_id != window]
    return sorted(panes, key=lambda pane: pane.tool_used, reverse=True)


def _settle_now(tmux: Tmux, meta: WorkspaceMeta) -> int:
    """Settle the layout at the side panes' current widths, after a pane has come or gone; returns the centre's width."""
    panes = _window_panes(tmux, meta.window)
    widths = {side: panes[meta.pane(side)].width for side in SIDE_PANES if meta.pane(side) in panes}
    return _settle(tmux, meta, widths, _window_width(tmux, meta.window))


def _tool_on_right(tmux: Tmux, meta: WorkspaceMeta) -> bool:
    """Columns layout with the shell panel shown: the shell holds the right side, where the context pane is."""
    return meta.layout == LAYOUT_COLUMNS and bool(_tool_pane_in(tmux, meta.window))


def _shell_on_right(tmux: Tmux, meta: WorkspaceMeta, panes: dict[str, PaneInfo]) -> str:
    """The shell panel's pane when it holds the right side (columns layout, the context pane not in the window), else "".

    Asks tmux only when the context pane is missing, so the usual width calls are unchanged.
    """
    if meta.layout != LAYOUT_COLUMNS or meta.right in panes:
        return ""
    return _tool_pane_in(tmux, meta.window)


def show_tool(tmux: Tmux, folder: str) -> str:
    """Show the shell panel of ``folder``. Columns layout: it takes the context pane's place, which is collapsed (its process
    and its saved width are kept); bottom layout: it joins beside the centre in the top row.

    A panel already shown is hidden first. The folder's hidden shell is reused, else a new one is made in a hidden window.
    The shell keeps running while it is hidden. The panel takes the focus. Returns its pane id.
    """
    meta = read_workspace_meta(tmux)
    if _tool_pane_in(tmux, meta.window):
        hide_tool(tmux)
        meta = read_workspace_meta(tmux)
    replaces_right = meta.layout == LAYOUT_COLUMNS and meta.right in _window_panes(tmux, meta.window)
    if replaces_right:
        _collapse(tmux, meta, "right", _window_panes(tmux, meta.window), _window_width(tmux, meta.window))
        meta = read_workspace_meta(tmux)
    alive = _hidden_tool_panes(tmux, folder)
    if alive:
        pane_id = alive[0].pane_id
    else:
        pane_id = tmux.run("new-window", "-d", "-t", tmux.names.session, "-n", TOOL_WINDOW, "-c", _format_literal(folder),
                           "-P", "-F", "#{pane_id}", shell_command())
        tmux.run("set-option", "-p", "-t", pane_id, tmux.names.opt("role"), TOOL_ROLE)
        tmux.run("set-option", "-p", "-t", pane_id, tmux.names.opt("tool_dir"), folder)
    tmux.run("set-option", "-p", "-t", pane_id, tmux.names.opt("tool_used"), str(int(time.time())))
    # Join at the final width: a shell joined narrow and then widened draws its prompt again on every open.
    panes = _window_panes(tmux, meta.window)
    if meta.layout == LAYOUT_BOTTOM:
        width = tool_panel_width(panes[meta.center].width - 1, _tool_wanted(tmux))
    else:
        left = panes[meta.left].width if meta.left in panes else None
        width = _shell_width(_window_width(tmux, meta.window), left, meta.right_w)
    tmux.run("join-pane", "-d", "-h", "-t", meta.center, "-s", pane_id, "-l", str(width))
    tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("tool_pane"), pane_id)
    if replaces_right:  # closing the panel brings the context pane back; a context pane that was collapsed stays so
        tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("tool_right"), "1")
    _settle_now(tmux, read_workspace_meta(tmux))
    tmux.run("select-pane", "-t", pane_id)
    return pane_id


def _settle_after_tool(tmux: Tmux, meta: WorkspaceMeta, restore_right: bool) -> None:
    """After the shell panel left: the context pane rejoins at its saved width when ``restore_right``, else the layout settles."""
    if restore_right:
        meta = read_workspace_meta(tmux)
        _expand(tmux, meta, ["right"], _window_panes(tmux, meta.window), _window_width(tmux, meta.window))
    else:
        _settle_now(tmux, read_workspace_meta(tmux))


def hide_tool(tmux: Tmux, restore: bool = True) -> bool:
    """Hide the shown shell panel; its process lives on in a hidden window. The centre takes the focus.

    When the shell had taken the context pane's place, ``restore`` brings the context pane back at its saved width; with
    ``restore`` False it stays collapsed (F3 and zen use that).
    Returns False when no shell panel is shown.
    """
    meta = read_workspace_meta(tmux)
    pane = _tool_pane_in(tmux, meta.window)
    if not pane:
        return False
    replaced = _session_option(tmux, tmux.names.opt("tool_right")) == "1"
    tmux.run("set-option", "-u", "-t", tmux.names.session, tmux.names.opt("tool_pane"))
    tmux.run("set-option", "-u", "-t", tmux.names.session, tmux.names.opt("tool_right"))
    tmux.run("set-option", "-p", "-t", pane, tmux.names.opt("tool_used"), str(int(time.time())))
    tmux.run("break-pane", "-d", "-s", pane, "-n", TOOL_WINDOW)
    _settle_after_tool(tmux, meta, replaced and restore)
    tmux.run("select-pane", "-t", meta.center)
    return True


def sync_tool(tmux: Tmux) -> bool:
    """The desk's pane-exited hook, for an exit of the shown shell panel's pane: the panel closes and a context pane the shell
    had replaced rejoins.

    Returns True when the layout was put right; False when the shown pane is still there or no panel is shown.
    """
    pane = _session_option(tmux, tmux.names.opt("tool_pane"))
    if not pane:
        return False
    meta = read_workspace_meta(tmux)
    if pane in _window_panes(tmux, meta.window):
        return False
    replaced = _session_option(tmux, tmux.names.opt("tool_right")) == "1"
    tmux.run("set-option", "-u", "-t", tmux.names.session, tmux.names.opt("tool_pane"))
    tmux.run("set-option", "-u", "-t", tmux.names.session, tmux.names.opt("tool_right"))
    _settle_after_tool(tmux, meta, replaced)
    tmux.run("select-pane", "-t", meta.center)
    return True


def toggle_tool_panel(tmux: Tmux, folder: str) -> str:
    """The F8 key and the [>_] button: hide the shown shell panel, else show the folder's shell.

    Returns "hidden" or "shown".
    """
    if hide_tool(tmux):
        return "hidden"
    show_tool(tmux, folder)
    return "shown"


def tool_shown(tmux: Tmux) -> bool:
    """Whether the shell panel is shown now (in the main window)."""
    return bool(_tool_pane_in(tmux, read_workspace_meta(tmux).window))


def shown_sides(tmux: Tmux) -> tuple[bool, bool]:
    """Whether the left and the right side pane are shown now: a collapsed pane waits in a hidden window."""
    meta = read_workspace_meta(tmux)
    panes = _window_panes(tmux, meta.window)
    return meta.pane("left") in panes, meta.pane("right") in panes


def running_tool_panes(tmux: Tmux) -> list[ConvPane]:
    """Live tool panes, shown or hidden. ``--restart`` keeps them; ``--kill`` ends them."""
    return [pane for pane in _session_panes(tmux) if pane.tool and not pane.dead]


def busy_tool_panes(tmux: Tmux, children: Callable[[], ProcessTable | None] | None = None) -> list[ConvPane]:
    """Live tool panes whose process has a child of its own, such as a job run from the shell. Auto exit waits for them.

    An unreadable process table counts every live tool pane as busy, as ``_centre_idle`` does.
    """
    live = running_tool_panes(tmux)
    if not live:
        return []
    table = (process_children if children is None else children)()
    if table is None:
        return live
    return [pane for pane in live if pane.pid and _descendants(table, pane.pid)]


def tmux_available() -> bool:
    return shutil.which("tmux") is not None


def kill_workspace(tmux: Tmux) -> bool:
    """Shut down the private desk-agy tmux server (all panes and background sessions)."""
    stopped = tmux.kill_server()
    if stopped:
        # Wait briefly for tmux to tear down the socket so an immediate restart never races.
        deadline = time.monotonic() + 1.0
        while tmux.has_session() and time.monotonic() < deadline:
            time.sleep(0.05)
    return stopped


def create_workspace(
    tmux: Tmux,
    cols: int,
    rows: int,
    conv_id: str | None,
    cwd: str,
    state_path: Path,
    interval: float | None,
    layout_path: Path | None = None,
    workspaces_path: Path | None = None,
    provider: Provider | None = None,
    idle_ttl: float | None = IDLE_TTL_MINUTES,
    idle_cap: int | None = IDLE_CAP,
    profile: DeskProfile | None = None,
    viewer: bool = False,
    provider_given: bool = True,
    window_only: bool = False,
) -> WorkspacePanes:
    """Create the detached session with three panes and return their ids.

    The sidebar is created as a placeholder and respawned last, once the centre
    pane id exists, because its command needs that id. Saved widths from
    ``layout_path`` (when given) replace the default proportions. ``workspaces_path``
    is handed to the sidebar so its workspace list matches the saved preferences.
    ``idle_ttl`` (minutes) and ``idle_cap`` reach the right and left panes, which reclaim parked conversations.
    ``interval``, ``idle_ttl`` and ``idle_cap`` are named in the pane commands only when not None, so a desk
    pane re-reads them from config.json; ``provider_given`` says whether ``provider`` was named on the command line.
    Every pane command names ``provider`` (the default provider when None) and the socket.
    ``viewer`` starts the centre as the transcript viewer instead of a CLI; no CLI runs until one is resumed.
    ``window_only`` builds the desk in a new window of the running session, which holds agents that must keep running.
    """
    provider = get_provider() if provider is None else provider
    primary = profile.primary if profile is not None else provider  # the sidebar starts new sessions with this one
    multi = profile is not None and profile.multi
    layout = profile.layout if profile is not None else LAYOUT_COLUMNS
    accent = profile.accent if profile is not None else BRAND_ACCENT
    saved = read_layout(layout_path) if layout_path is not None else None
    if layout == LAYOUT_BOTTOM:
        left_w, _center_w = bottom_layout_widths(cols, saved)
        right_w = bottom_height(rows, cols)  # rows, not columns: the context strip is under the sidebar and centre
    else:
        left_w, _center_w, right_w = layout_widths(cols, saved)
    home = str(Path.home())
    if window_only:  # the session holds agents: the desk gets a window of its own and the session is kept
        left = tmux.run("new-window", "-d", "-t", tmux.names.session, "-c", _format_literal(home), "-P", "-F", "#{pane_id}")
    else:
        left = tmux.run("new-session", "-d", "-s", tmux.names.session, "-x", str(cols), "-y", str(rows),
                        "-c", _format_literal(home), "-P", "-F", "#{pane_id}")
    try:
        _configure_session(tmux, primary, accent)

        start = existing_dir(cwd)
        if viewer:
            centre_command = viewer_command(state_path, interval, layout_path, provider=primary, socket=tmux.socket,
                                            profile=profile, idle_cap=idle_cap, provider_given=provider_given)
        else:
            centre_command = center_command(conv_id, start, provider=provider, socket=tmux.socket, profile=profile)
        center = tmux.run("split-window", "-h", "-t", left, "-l", str(cols - left_w - 1), "-c", _format_literal(start),
                          "-P", "-F", "#{pane_id}", centre_command)
        if viewer:  # no conversation and no last_used stamp: the viewer is never a conversation pane
            tmux.run("set-option", "-p", "-t", center, tmux.names.opt("role"), VIEWER_ROLE)
        else:
            tmux.run("set-option", "-p", "-t", center, tmux.names.opt("conv"), conv_id or "")
            tmux.run("set-option", "-p", "-t", center, tmux.names.opt("provider"), provider.name)
            tmux.run("set-option", "-p", "-t", center, tmux.names.opt("last_used"), str(int(time.time())))
        _configure_center_pane(tmux, center)
        # The bottom layout's context pane is a full-width strip (-f), and its -l is a height.
        right_split = ["split-window", "-v", "-f"] if layout == LAYOUT_BOTTOM else ["split-window", "-h"]
        right = tmux.run(*right_split, "-t", center, "-l", str(right_w), "-c", _format_literal(home),
                         "-P", "-F", "#{pane_id}",
                         pane_shell_command(right_args(state_path, interval, layout_path, idle_ttl, idle_cap),
                                            provider=provider, socket=tmux.socket, profile=profile))
        _record_workspace(tmux, left, center, right, left_w, right_w, win_w=cols, layout=layout)
        if layout == LAYOUT_BOTTOM:
            _record_tool_wanted(tmux, saved)
        tmux.run("respawn-pane", "-k", "-t", left, "-c", _format_literal(home),
                 pane_shell_command(sidebar_args(state_path, center, interval, layout_path, workspaces_path, idle_cap),
                                    provider=primary, socket=tmux.socket, profile=profile,
                                    explicit_provider=multi and provider_given))
        _bind_toggles(tmux, provider, profile, layout_path=layout_path)
        _configure_copy_mode(tmux)
        _configure_scrollbars(tmux)
        tmux.run("select-pane", "-t", center)
        if window_only:  # the session's current window is still an agent's, and attach would show only that
            tmux.run("select-window", "-t", center)
    except BaseException:
        # A half-built session would be attached to on the next launch, so remove it before failing.
        # Into an existing session only the new window goes: that session holds agents that must keep running.
        if window_only:
            _discard_window(tmux, left)
        else:
            _discard_session(tmux)
        raise
    return WorkspacePanes(left=left, center=center, right=right)


def _configure_session(tmux: Tmux, primary: Provider, accent: str) -> None:
    """Session and server options of the desk and its status bar. Applied at each build and again when a repair rebuilds."""
    tmux.run("set-option", "-s", "escape-time", "10")
    tmux.run("set-option", "-s", "focus-events", "on")
    tmux.run("set-option", "-t", tmux.names.session, "mouse", "on")
    tmux.run("set-option", "-t", tmux.names.session, "status", "off")
    tmux.run("set-option", "-w", "-t", tmux.names.session, "pane-border-style", "fg=brightblack")
    tmux.run("set-option", "-w", "-t", tmux.names.session, "pane-active-border-style", f"fg={desk_labels(primary.labels, accent).accent_tmux}")
    _configure_status_bar(tmux)


def _discard_session(tmux: Tmux) -> None:
    """Best-effort removal of the workspace session after a failed build; the original error still propagates."""
    try:
        tmux.run("kill-session", "-t", tmux.names.session)
    except TmuxError:
        pass


def _kill_pane(tmux: Tmux, pane_id: str) -> None:
    """Best-effort kill of one pane: it may be gone already."""
    try:
        tmux.run("kill-pane", "-t", pane_id)
    except TmuxError:
        pass


def _discard_window(tmux: Tmux, pane_id: str) -> None:
    """Best-effort removal of the window holding ``pane_id``, after a failed build into an existing session."""
    try:
        tmux.run("kill-window", "-t", pane_id)
    except TmuxError:
        pass


def toggle_command(
    target: str,
    socket: str,
    provider: Provider | None = None,
    profile: DeskProfile | None = None,
) -> str:
    """Shell command a tmux binding runs to collapse or expand a pane. It is a run-shell command, so tmux expands its formats."""
    provider = get_provider() if provider is None else provider
    multi = profile is not None and profile.multi
    return _format_literal(shlex.join([*self_command(provider, profile), "--toggle-pane", target, "--tmux-socket", socket,
                                       *_provider_flags(provider, multi=multi)]))


def _configure_status_bar(tmux: Tmux) -> None:
    """Static status options; the text and on/off state are set by ``sync_collapsed_status``."""
    tmux.run("set-option", "-t", tmux.names.session, "status-style", "bg=default,fg=default")
    tmux.run("set-option", "-t", tmux.names.session, "status-justify", "centre")
    tmux.run("set-option", "-t", tmux.names.session, "status-left-length", "40")
    tmux.run("set-option", "-t", tmux.names.session, "status-right-length", "40")
    tmux.run("set-option", "-w", "-t", tmux.names.session, "window-status-separator", "")
    # The window list is the only thing in the centre of the bar, so the hint lives there.
    # Hidden conversation windows stay blank so the hint is not repeated for each of them.
    tmux.run("set-option", "-w", "-t", tmux.names.session, "window-status-format", "")
    tmux.run("set-option", "-w", "-t", tmux.names.session, "window-status-current-format", STATUS_HINT)


def _record_workspace(
    tmux: Tmux,
    left: str,
    center: str,
    right: str,
    left_w: int,
    right_w: int,
    win_w: int | None = None,
    layout: str = LAYOUT_COLUMNS,
    window: str | None = None,
) -> None:
    """Session user options that let later invocations find the panes and their last widths.

    ``window`` names the main window when ``left`` is not in it (a side pane made for a repair waits in its own window).
    """
    window = tmux.run("display-message", "-p", "-t", left, "#{window_id}") if window is None else window
    options: list[tuple[str, str]] = [
        (tmux.names.opt("win"), window),
        (tmux.names.opt("left"), left),
        (tmux.names.opt("center"), center),
        (tmux.names.opt("right"), right),
        (tmux.names.opt("left_w"), str(left_w)),
        (tmux.names.opt("right_w"), str(right_w)),
    ]
    if win_w is not None:
        options.append((tmux.names.opt("win_w"), str(win_w)))
    if layout != LAYOUT_COLUMNS:  # columns is the default, so the options of the existing desks stay as they were
        options.append((tmux.names.opt("layout"), layout))
    for name, value in options:
        tmux.run("set-option", "-t", tmux.names.session, name, value)


def tool_command_line(
    args: Sequence[str],
    socket: str,
    provider: Provider | None = None,
    profile: DeskProfile | None = None,
    state_path: Path | None = None,
    layout_path: Path | None = None,
) -> str:
    """Shell command that runs the desk's shell panel action ``args`` (``--tool-panel``) on ``socket``.

    It is a run-shell command (a binding, the pane-exited hook or the [>_] button), so tmux expands its formats and the
    paths and socket name in it are format-escaped.
    """
    provider = get_provider() if provider is None else provider
    multi = profile is not None and profile.multi
    state = [] if state_path is None else ["--state-file", str(state_path)]
    return _format_literal(shlex.join([*self_command(provider, profile), *args, "--tmux-socket", socket,
                                       *_provider_flags(provider, multi=multi), *state, *_layout_args(layout_path)]))


def _layout_args(layout_path: Path | None) -> list[str]:
    return [] if layout_path is None else ["--layout-file", str(layout_path)]


def _bind_toggles(
    tmux: Tmux,
    provider: Provider | None = None,
    profile: DeskProfile | None = None,
    state_path: Path | None = None,
    layout_path: Path | None = None,
) -> None:
    for key, target in TOGGLE_BINDINGS:
        tmux.run("bind-key", "-n", key, "run-shell", toggle_command(target, tmux.socket, provider, profile))
    # The shell panel: F8 shows or hides it, and the pane-exited hook puts the layout right when the panel's shell exits.
    toggle = tool_command_line(["--tool-panel", "toggle"], tmux.socket, provider, profile, state_path)
    tmux.run("bind-key", "-n", TOOL_KEY, "run-shell", toggle)
    sync = tool_command_line(["--tool-panel", "sync"], tmux.socket, provider, profile, state_path)
    # A border drag ends here: the widths on screen are saved, the shell panel's too (no side app sees its border move).
    save = tool_command_line(["--tool-panel", "save"], tmux.socket, provider, profile, state_path, layout_path)
    tmux.run("bind-key", "-n", "MouseDragEnd1Border", "run-shell", "-b", save)
    exited = "#{==:#{hook_pane},#{" + tmux.names.opt("tool_pane") + "}}"
    tmux.run("set-hook", "-g", "pane-exited", f"if-shell -F {_tmux_quoted(exited)} {_tmux_quoted('run-shell -b ' + _tmux_quoted(sync))}")
    # F1 shows the help of the focused pane in a popup. display-popup does not expand formats in its command, so the popup
    # asks tmux for the focused pane itself (focused_pane_role).
    cols, rows = SHORTCUTS_POPUP_SIZE
    command = pane_shell_command(["--shortcuts"], provider=provider, socket=tmux.socket, profile=profile)
    tmux.run("bind-key", "-n", "F1", "display-popup", "-E", "-w", cols, "-h", rows, "-T", " Shortcuts ", command)


def focused_pane_role(tmux: Tmux) -> str:
    """Role of the pane the client has focused, for the shortcut help: left, right, center (the viewer) or cli (an agent's pane).

    Raises ``TmuxError`` when the session has no desk panes recorded.
    """
    pane = tmux.run("display-message", "-p", "-t", tmux.names.session, "#{pane_id}")
    meta = read_workspace_meta(tmux)
    if pane == meta.left:
        return LEFT
    if pane == meta.right:
        return RIGHT
    if tmux.run("display-message", "-p", "-t", pane, "#{" + tmux.names.opt("role") + "}") == VIEWER_ROLE:
        return CENTER
    return CLI


def detect_clipboard_command(
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> str | None:
    """Return a system-clipboard sink command for tmux ``copy-command``, or None."""
    env = os.environ if env is None else env
    if env.get("DISPLAY"):
        if which("xclip") and which("termux-clipboard-set"):
            # On Termux, DISPLAY often outlives the X server (or never had one), so fall back
            # at copy time. The temp file lets both sinks read the same selection.
            return (
                'f=$(mktemp) && cat >"$f" && '
                '{ xclip -in -selection clipboard <"$f" >/dev/null 2>&1 || termux-clipboard-set <"$f"; }; '
                'rm -f "$f"'
            )
        if which("xclip"):
            # Close stdout/stderr so xclip's forked selection-owner process never hangs tmux.
            return "xclip -in -selection clipboard >/dev/null 2>&1"
        if which("xsel"):
            return "xsel --clipboard --input"
    if env.get("WAYLAND_DISPLAY") and which("wl-copy"):
        return "wl-copy"
    if which("pbcopy"):
        return "pbcopy"
    if which("termux-clipboard-set"):
        return "termux-clipboard-set"
    return None


def _configure_center_pane(tmux: Tmux, pane_id: str) -> None:
    """Give conversation panes a wider touch-friendly scrollbar slider (tmux 3.6+)."""
    try:
        tmux.run("set-option", "-p", "-t", pane_id, "pane-scrollbars-style", CENTER_SCROLLBAR_STYLE)
    except TmuxError as exc:
        if "option" not in str(exc).lower():
            raise


def _configure_scrollbars(tmux: Tmux) -> None:
    """Enable overlay auto-hide scrollbars and slider drag-to-exit on tmux 3.6+."""
    for option, value in (
        ("pane-scrollbars", "auto-hide"),
        ("pane-scrollbars-position", "right"),
        ("pane-scrollbars-timeout", SCROLLBAR_TIMEOUT_MS),
    ):
        try:
            tmux.run("set-option", "-g", option, value)
        except TmuxError as exc:
            if "option" not in str(exc).lower():
                raise
    try:
        tmux.run(
            "bind-key", "-T", "root", "MouseDrag1ScrollbarSlider",
            'if-shell -F -t = "#{pane_in_mode}" "send-keys -X scroll-to-mouse" "copy-mode -S"',
        )
    except TmuxError as exc:
        if "key" not in str(exc).lower():
            raise


def _configure_copy_mode(tmux: Tmux) -> None:
    """Keep mouse drag selections highlighted, copy on release, and wire touch-scroll toggle."""
    tmux.run("set-option", "-s", "set-clipboard", "on")
    tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("touch_scroll"), "0")
    copy_cmd = detect_clipboard_command()
    if copy_cmd:
        try:
            tmux.run("set-option", "-s", "copy-command", copy_cmd)
        except TmuxError as exc:
            # tmux < 3.2 does not have copy-command; leave OSC 52 / paste-buffer active.
            if "option" not in str(exc).lower():
                raise

    touch = tmux.names.opt("touch_scroll")
    toggle_touch_cmd = (
        f'if-shell -F "#{{==:#{{{touch}}},1}}" '
        f'"set-option -t {tmux.names.session} {touch} 0 ; '
        f"display-message 'Touch mode: Select (drag to select & copy)'\" "
        f'"set-option -t {tmux.names.session} {touch} 1 ; '
        f"display-message 'Touch mode: Scroll (drag to scroll)'\""
    )
    for key in TOUCH_SCROLL_KEYS:
        tmux.run("bind-key", "-n", key, toggle_touch_cmd)

    tmux.run(
        "bind-key", "-T", "root", "MouseDrag1Pane",
        'if-shell -F -t = "#{||:#{pane_in_mode},#{mouse_any_flag}}" '
        '"send-keys -M" '
        f'"if-shell -F -t = \'#{{==:#{{{touch}}},1}}\' \'copy-mode -S\' \'copy-mode -M\'"',
    )

    # tmux 3.8 creates a floating pane on Ctrl+drag, which is easy to hit by accident on touch screens.
    for key in ("C-MouseDrag1Pane", "C-MouseDrag1Empty"):
        try:
            tmux.run("unbind-key", "-n", key)
        except TmuxError as exc:
            if "key" not in str(exc).lower():
                raise

    for event, selector in (("DoubleClick1Pane", "select-word"), ("TripleClick1Pane", "select-line")):
        tmux.run(
            "bind-key", "-T", "root", event,
            'select-pane -t = ; if-shell -F -t = "#{||:#{pane_in_mode},#{mouse_any_flag}}" '
            f'"send-keys -M" "copy-mode -H ; send-keys -X {selector} ; send-keys -X copy-pipe-no-clear"',
        )

    for table in COPY_MODE_TABLES:
        tmux.run(
            "bind-key", "-T", table, "MouseDrag1Pane",
            f'select-pane ; if-shell -F "#{{==:#{{{touch}}},1}}" '
            '"send-keys -X scroll-to-mouse" "send-keys -X begin-selection"',
        )
        tmux.run(
            "bind-key", "-T", table, "MouseDragEnd1Pane",
            'if-shell -F "#{selection_present}" "send-keys -X copy-pipe-no-clear"',
        )
        tmux.run(
            "bind-key", "-T", table, "WheelUpPane",
            f"select-pane ; send-keys -X -N {WHEEL_SCROLL_LINES} scroll-up",
        )
        tmux.run(
            "bind-key", "-T", table, "WheelDownPane",
            f"select-pane ; send-keys -X -N {WHEEL_SCROLL_LINES} scroll-down",
        )
        tmux.run(
            "bind-key", "-T", table, "MouseDown1Pane",
            'select-pane ; if-shell -F "#{==:#{scroll_position},0}" "send-keys -X cancel" "send-keys -X clear-selection"',
        )
        for event, selector in (("DoubleClick1Pane", "select-word"), ("TripleClick1Pane", "select-line")):
            tmux.run(
                "bind-key", "-T", table, event,
                f"select-pane ; send-keys -X {selector} ; send-keys -X copy-pipe-no-clear",
            )
        tmux.run("bind-key", "-T", table, "Enter", "send-keys", "-X", "copy-pipe-and-cancel")
        tmux.run("bind-key", "-T", table, "y", "send-keys", "-X", "copy-pipe-and-cancel")
        tmux.run(
            "bind-key", "-T", table, "C-c",
            "if-shell", "-F", "#{selection_present}",
            "send-keys -X copy-pipe-and-cancel",
            "send-keys -X cancel",
        )


def load_conversations(limit: int = 200, *, provider: Provider | None = None) -> list[ConversationSummary]:
    """Conversations of ``provider`` (the default provider when None). Module-level so tests can patch it."""
    return (get_provider() if provider is None else provider).list_conversations(limit=limit)


def initial_pick(
    conversations: list[ConversationSummary], default_provider: str, new_title: str = NEW_TITLE,
) -> tuple[str | None, str, str, str]:
    """Most recent conversation with its provider, or a fresh session of ``default_provider`` in home.

    Returns ``(conversation_id, workspace, title, provider)``.
    """
    if not conversations:
        return None, str(Path.home()), new_title, default_provider
    newest = conversations[0]
    return newest.conversation_id, newest.workspace_path, newest.title, newest.provider or default_provider


def ensure_workspace(
    tmux: Tmux,
    cols: int,
    rows: int,
    interval: float | None,
    state_path: Path,
    layout_path: Path | None = None,
    workspaces_path: Path | None = None,
    provider: Provider | None = None,
    idle_ttl: float | None = IDLE_TTL_MINUTES,
    idle_cap: int | None = IDLE_CAP,
    profile: DeskProfile | None = None,
    provider_given: bool = True,
) -> bool:
    """Create the session unless it already exists. Returns True when something was created.

    A session that already runs is repaired instead: only its missing or dead desk panes are made (see
    ``restore_desk_panes``). A multi-provider ``profile`` opens on the newest conversation of any of its providers;
    otherwise on the provider's newest. With no conversations, a fresh session of the default provider starts.
    """
    provider = get_provider() if provider is None else provider
    running = tmux.has_session()
    if running:
        restored = restore_desk_panes(tmux, state_path, interval, layout_path, workspaces_path, provider,
                                      idle_ttl, idle_cap, profile, provider_given)
        if restored is not None:
            return restored
        stop_desk_panes(tmux)  # no centre and no side on screen: the leftover desk panes make way for a new window
    multi = profile is not None and profile.multi
    if multi:
        conversations = merge_conversations(load_conversations(provider=each) for each in profile.providers.values())
        default = profile.primary
    else:
        conversations = load_conversations(provider=provider)
        default = provider
    conv_id, workspace, title, name = initial_pick(conversations, default.name, tmux.names.new_title)
    start = profile.provider(name) if multi else provider
    if conv_id is None:
        conv_id = new_session_id(start)  # a provider with its own session id starts as the active conversation
    write_active_state(
        ActiveState(
            conversation_id=conv_id,
            workspace_path=workspace,
            title=title,
            launched_at=now_iso(),
            known_ids=tuple(conv.conversation_id for conv in conversations),
            provider=start.name,
        ),
        state_path,
    )
    # A viewer desk opens on the newest conversation without a CLI. With no conversation at all there is nothing
    # to view, so a fresh session starts as before.
    viewer = profile is not None and profile.viewer and bool(conversations)
    create_workspace(tmux, cols, rows, conv_id, workspace, state_path, interval, layout_path, workspaces_path, start,
                     idle_ttl=idle_ttl, idle_cap=idle_cap, profile=profile, viewer=viewer, provider_given=provider_given,
                     window_only=running)
    return True


def restore_desk_panes(
    tmux: Tmux,
    state_path: Path,
    interval: float | None,
    layout_path: Path | None,
    workspaces_path: Path | None,
    provider: Provider,
    idle_ttl: float | None,
    idle_cap: int | None,
    profile: DeskProfile | None,
    provider_given: bool,
) -> bool | None:
    """Recreate the dead or missing desk panes of a running session beside its centre. Agent panes are not touched.

    Returns True when a pane was made, False when nothing was missing or the session has no readable desk options (it is
    left alone), and None when neither a centre nor a side pane is on screen: the caller then builds a new window.
    The layout follows the settings only when both sides are missing (a restart); otherwise the surviving side keeps it.
    """
    try:
        meta = read_workspace_meta(tmux)
    except TmuxError:
        return False
    panes = _session_panes(tmux)
    for pane in panes:
        if pane.dead:
            _kill_pane(tmux, pane.pane_id)
    live = {pane.pane_id: pane for pane in panes if not pane.dead}
    main = [pane_id for pane_id, pane in live.items() if pane.window_id == meta.window]
    centres = [pane_id for pane_id in main if pane_id not in (meta.left, meta.right)
               and not live[pane_id].tool]
    if len(centres) > 1:
        raise TmuxError("the main window holds more than one centre pane; stop the workspace with --kill")
    if not centres and not any(meta.pane(side) in main for side in SIDE_PANES):
        return None
    primary = profile.primary if profile is not None else provider
    accent = profile.accent if profile is not None else BRAND_ACCENT
    missing = [side for side in SIDE_PANES if meta.pane(side) not in live]
    made = False
    if not centres:  # the viewer is gone but the sides stay: a new viewer goes between them, as the sidebar would put it
        viewer = viewer_command(state_path, interval, layout_path, provider=primary, socket=tmux.socket, profile=profile,
                                idle_cap=idle_cap, provider_given=provider_given)
        if not restore_centre(tmux, viewer, layout_path):
            return False
        made = True
        meta = read_workspace_meta(tmux)
    centre = centres[0] if centres else meta.center
    if not missing:
        return made
    window_w = _window_width(tmux, meta.window)
    layout = profile.layout if profile is not None and len(missing) == len(SIDE_PANES) else meta.layout
    saved = read_layout(layout_path) if layout_path is not None else SavedLayout()
    if layout == LAYOUT_BOTTOM:
        left_w, _centre_w = bottom_layout_widths(window_w, saved)
        right_w = bottom_height(_window_height(tmux, meta.window), window_w)
    else:
        left_w, _centre_w, right_w = layout_widths(window_w, saved)
    home = str(Path.home())
    multi = profile is not None and profile.multi
    ids = {side: meta.pane(side) for side in SIDE_PANES}  # a side still alive keeps its pane
    for side in missing:  # made in a window of their own, then joined beside the centre by _expand
        if side == "left":
            command = pane_shell_command(sidebar_args(state_path, centre, interval, layout_path, workspaces_path, idle_cap),
                                         provider=primary, socket=tmux.socket, profile=profile,
                                         explicit_provider=multi and provider_given)
        else:
            command = pane_shell_command(right_args(state_path, interval, layout_path, idle_ttl, idle_cap),
                                         provider=provider, socket=tmux.socket, profile=profile)
        ids[side] = tmux.run("new-window", "-d", "-t", tmux.names.session, "-n", f"hidden-{side}", "-c", _format_literal(home),
                             "-P", "-F", "#{pane_id}", command)
    _record_workspace(tmux, ids["left"], centre, ids["right"], left_w, right_w, win_w=window_w, layout=layout,
                      window=meta.window)
    if layout == LAYOUT_BOTTOM:
        _record_tool_wanted(tmux, saved)
    if layout == LAYOUT_COLUMNS:  # the option is left unset for columns, as a new session leaves it
        tmux.run("set-option", "-u", "-t", tmux.names.session, tmux.names.opt("layout"))
    _configure_session(tmux, primary, accent)
    _bind_toggles(tmux, provider, profile, state_path, layout_path=layout_path)
    _configure_copy_mode(tmux)
    _configure_scrollbars(tmux)
    fresh = read_workspace_meta(tmux)
    _expand(tmux, fresh, missing, _window_panes(tmux, fresh.window), window_w)
    sync_collapsed_status(tmux, fresh)
    return True


def running_agent_panes(tmux: Tmux) -> list[ConvPane]:
    """Live panes that run an agent CLI: every pane of the session except the desk's sidebar, context pane and viewers."""
    desk = {_session_option(tmux, tmux.names.opt(side)) for side in SIDE_PANES}
    return [pane for pane in _session_panes(tmux)
            if not pane.dead and not pane.viewer and not pane.tool and pane.pane_id not in desk]


def stop_desk_panes(tmux: Tmux) -> None:
    """Kill the desk's own panes (sidebar, context pane and every transcript viewer), wherever they are.

    The agent panes are left running; ``ensure_workspace`` then rebuilds the desk's panes around them.
    """
    meta = read_workspace_meta(tmux)
    panes = _session_panes(tmux)
    others = [pane for pane in panes if pane.window_id == meta.window and not pane.dead
              and pane.pane_id not in (meta.left, meta.right) and not pane.tool]
    if len(others) > 1:  # refused before anything is killed: the repair would not know which pane is the centre
        raise TmuxError("the main window holds more than one centre pane; stop the workspace with --kill")
    for pane in panes:
        if pane.pane_id in (meta.left, meta.right) or pane.viewer:
            _kill_pane(tmux, pane.pane_id)


def detach_pane_client(tmux: Tmux, pane_id: str) -> None:
    """Detach the tmux client showing ``pane_id``, which is what Ctrl+C in a desk pane does. The pane's process keeps running."""
    if not pane_id:
        return
    try:
        for line in tmux.run("list-clients", "-F", "#{client_name} #{pane_id}").splitlines():
            name, _, active = line.partition(" ")
            if active == pane_id:
                tmux.run("detach-client", "-t", name)
    except TmuxError:
        pass


def attach_argv(socket: str = TMUX_SOCKET, session: str = SESSION_NAME) -> list[str]:
    return ["tmux", "-L", socket, "attach-session", "-t", session]


def attach_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for attaching from inside another tmux: drop ``TMUX`` so nesting is allowed."""
    env = dict(os.environ if base is None else base)
    env.pop("TMUX", None)
    return env


@dataclass(frozen=True)


class ConvPane:
    """One pane in the workspace session, with the conversation options stamped on it."""

    pane_id: str
    window_id: str
    dead: bool
    conv_id: str
    last_used: int
    provider: str = ""  # provider name stamped on the pane; empty for panes made before the option existed
    role: str = ""  # VIEWER_ROLE for the transcript viewer; empty for every other pane
    pid: int = 0  # the pane's process (the runner); 0 when tmux did not say
    tool_dir: str = ""  # TOOL_ROLE panes: the folder the tool started in
    tool_used: int = 0  # TOOL_ROLE panes: when the panel was last shown or hidden (epoch seconds)

    @property
    def viewer(self) -> bool:
        return self.role == VIEWER_ROLE


    @property
    def tool(self) -> bool:
        return self.role == TOOL_ROLE


def _session_panes(tmux: Tmux) -> list[ConvPane]:
    conv, last_used, provider = tmux.names.opt("conv"), tmux.names.opt("last_used"), tmux.names.opt("provider")
    role = tmux.names.opt("role")
    tool_dir, tool_used = tmux.names.opt("tool_dir"), tmux.names.opt("tool_used")
    out = tmux.run("list-panes", "-s", "-t", tmux.names.session, "-F",
                   f"#{{pane_id}}\t#{{window_id}}\t#{{pane_dead}}\t#{{{conv}}}\t#{{{last_used}}}\t#{{{provider}}}\t#{{{role}}}"
                   f"\t#{{pane_pid}}\t#{{{tool_dir}}}\t#{{{tool_used}}}")
    panes = []
    for line in out.splitlines():
        # run() strips the whole output, so trailing empty fields may be gone: pad them back.
        fields = (line.split("\t") + [""] * 10)[:10]
        (pane_id, window_id, dead, conv_id, last_used_text, provider_name, role_name, pid_text,
         tool_dir_path, tool_used_text) = fields
        panes.append(ConvPane(pane_id, window_id, dead == "1", conv_id,
                              int(last_used_text) if last_used_text.isdigit() else 0, provider_name, role_name,
                              int(pid_text) if pid_text.isdigit() else 0, tool_dir_path,
                              int(tool_used_text) if tool_used_text.isdigit() else 0))
    return panes


def conv_has_pane(tmux: Tmux, conv_id: str, provider: str) -> bool:
    """True when a live pane of this desk, centre or hidden, runs ``conv_id`` of ``provider``."""
    return any(not pane.dead and not pane.viewer and pane.conv_id == conv_id
               and (not pane.provider or pane.provider == provider)
               for pane in _session_panes(tmux))


def stamp_centre_pane(tmux: Tmux, conv_id: str, provider: str) -> None:
    """Stamp the centre pane with ``conv_id`` and ``provider`` when it carries no conversation yet.

    A new agy conversation gets its id from the Right pane after launch, and the centre pane keeps an empty ``conv``
    until the next switch away. Pinning that conversation stamps the pane, so the pane is found and its pin protects it.
    """
    center = _session_option(tmux, tmux.names.opt("center"))
    pane = next((each for each in _session_panes(tmux) if center and each.pane_id == center), None)
    if pane is None or pane.dead or pane.viewer or pane.conv_id or (pane.provider and pane.provider != provider):
        return
    tmux.run("set-option", "-p", "-t", center, tmux.names.opt("conv"), conv_id)
    tmux.run("set-option", "-p", "-t", center, tmux.names.opt("provider"), provider)


def _session_option(tmux: Tmux, name: str) -> str:
    """A session option by its full name (see ``TmuxNames.opt``); empty when it is not set."""
    try:
        return tmux.run("show-options", "-v", "-t", tmux.names.session, name)
    except TmuxError:
        return ""


# ---- idle reclaim ----------------------------------------------------------------------------


ProcessTable = Mapping[int, Sequence[int]]  # parent pid -> child pids


@dataclass(frozen=True)


class HiddenPane:
    """A parked conversation pane as the reclaim policy sees it. Times are epoch seconds."""

    pane_id: str
    status: str  # RUN_BUSY, RUN_IDLE, RUN_WAITING or RUN_BACKGROUND
    hidden_since: float  # when the pane was last switched away from (its last_used stamp)
    status_since: float | None = None  # when the status began; None when the conversation has no live marker
    has_children: bool = False  # the agent process has a child, such as a background job
    age_rule: bool = True  # False for a provider with no status times (agy): it is only ever reclaimed by the cap
    pinned: bool = False  # its conversation is pinned in the shared pins file: never reclaimed, and not counted towards the cap


def _parked_since(pane: HiddenPane) -> float:
    """When the pane became idle and hidden, whichever was later: a long-idle session just switched away from is not old."""
    return pane.hidden_since if pane.status_since is None else max(pane.status_since, pane.hidden_since)


def reclaim(panes: Sequence[HiddenPane], now: float, ttl: float, idle_cap: int) -> list[str]:
    """Pane ids to kill. ``now`` and ``ttl`` are seconds; a ``ttl`` of 0 turns the age rule off.

    Only idle panes without child processes are candidates. Busy, waiting, background-shell, pinned and guarded
    panes are neither reclaimed nor counted towards ``idle_cap``. An idle pane goes once it has been idle
    and hidden for ``ttl``, timed from the later of the two. Of the rest, the ones parked longest go
    until ``idle_cap`` remain.
    """
    doomed: list[str] = []
    kept: list[HiddenPane] = []
    for pane in panes:
        if pane.status != RUN_IDLE or pane.has_children or pane.pinned:
            continue
        if ttl > 0 and pane.age_rule and now - _parked_since(pane) >= ttl:
            doomed.append(pane.pane_id)
        else:
            kept.append(pane)
    surplus = len(kept) - idle_cap
    if surplus > 0:
        kept.sort(key=_parked_since)
        doomed += [pane.pane_id for pane in kept[:surplus]]
    return doomed


def read_proc_table(proc_root: Path = PROC_ROOT) -> dict[int, list[int]]:
    """Parent pid -> child pids from ``<proc_root>/<pid>/stat``. Raises OSError or ValueError when unreadable."""
    table: dict[int, list[int]] = {}
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue  # the process exited during the scan
        table.setdefault(_stat_ppid(stat), []).append(int(entry.name))
    return table


def _stat_ppid(stat: str) -> int:
    """Parent pid from a stat line. The command name is in parentheses and may hold spaces, so count from its last ``)``."""
    fields = stat[stat.rindex(")") + 1:].split()  # state, then ppid
    if len(fields) < 2:
        raise ValueError(f"short stat line: {stat!r}")
    return int(fields[1])


def _ps_output() -> str:
    proc = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise OSError(f"ps exited with {proc.returncode}")
    return proc.stdout


def read_ps_table(output: Callable[[], str] = _ps_output) -> dict[int, list[int]]:
    """Parent pid -> child pids from ``ps -A -o pid=,ppid=``. Raises OSError or ValueError when it fails or is malformed."""
    table: dict[int, list[int]] = {}
    for line in output().splitlines():
        if line.strip():
            pid, ppid = line.split()
            table.setdefault(int(ppid), []).append(int(pid))
    return table


def process_children(proc_root: Path = PROC_ROOT, ps_output: Callable[[], str] = _ps_output) -> ProcessTable | None:
    """Parent pid -> child pids for all processes, from /proc or else from ps. None when neither can be read."""
    try:
        return read_proc_table(proc_root)
    except (OSError, ValueError):
        pass
    try:
        return read_ps_table(ps_output)
    except (OSError, ValueError):
        return None


def reclaim_hidden(
    tmux: Tmux,
    provider: Provider,
    idle_ttl: float,
    idle_cap: int,
    children: Callable[[], ProcessTable | None] | None = None,
    providers: Mapping[str, Provider] | None = None,
    pins_file: Path | None = None,
) -> list[str]:
    """Kill the parked conversation panes that ``reclaim`` picks, and return their pane ids.

    ``idle_ttl`` is in minutes. Each pane's own provider decides whether the age rule applies: a provider whose
    ``reports_status_since`` is False is only held to ``idle_cap`` (claude and agy both report it). ``providers`` maps names to the providers of a
    multi-provider desk; a pane names its provider in its option, and only a multi-provider desk skips panes
    without one. The centre and side panes are never candidates. A pane whose (provider, conversation) is pinned in
    the pins file (``pins_file``, default: the shared one) is never killed; the file is read again before each kill.
    ``children`` returns the process table, or None when it cannot be read, and then every live process counts as
    having children; it defaults to ``process_children``.
    """
    opt = tmux.names.opt
    fixed = {pane for pane in (_session_option(tmux, opt(name)) for name in ("center", "left", "right")) if pane}
    main_window = _session_option(tmux, opt("win"))
    desk = dict(providers) if providers is not None else {getattr(provider, "name", ""): provider}
    multi = len(desk) > 1
    # A pane without a last_used stamp is still being set up (the right pane sweeps while a switch creates one).
    hidden = [pane for pane in _session_panes(tmux)
              if pane.window_id != main_window and pane.pane_id not in fixed and pane.last_used > 0
              and not pane.viewer and not pane.tool  # the viewer and the tool panels run no conversation
              and (not multi or pane.provider in desk)]  # a multi-provider desk keeps only panes of its own providers
    if not hidden:
        return []
    owners = [desk.get(pane.provider, provider) for pane in hidden]
    live: dict[int, Mapping[str, LiveSession]] = {}
    for owner in owners:
        if id(owner) not in live:
            live[id(owner)] = owner.live_states()
    states = [live[id(owner)].get(pane.conv_id) if pane.conv_id else None for pane, owner in zip(hidden, owners)]
    table: ProcessTable | None = {}
    if any(state is None and pane.pid for pane, state in zip(hidden, states)) or any(
            state is not None and state.pid is not None and state.status == RUN_IDLE for state in states):
        table = (process_children if children is None else children)()
    pins_file = pins_path() if pins_file is None else pins_file
    pins = load_pins(pins_file)
    candidates = []
    for pane, owner, state in zip(hidden, owners, states):
        pinned = pane.conv_id != "" and (getattr(owner, "name", ""), pane.conv_id) in pins
        if state is None:  # no live marker: only the hidden time is known, so the pane's own process tree decides
            working = pane.pid > 0 and (table is None or _agent_has_job(table, pane.pid))
            candidates.append(HiddenPane(pane.pane_id, RUN_IDLE, float(pane.last_used), age_rule=owner.reports_status_since,
                                         has_children=working, pinned=pinned))
            continue
        guarded = state.pid is not None and (table is None or state.pid in table)
        candidates.append(HiddenPane(pane.pane_id, state.status, float(pane.last_used), state.status_since, guarded,
                                     owner.reports_status_since, pinned))
    doomed = reclaim(candidates, time.time(), idle_ttl * 60, idle_cap)
    snapshot = {pane.pane_id: (pane.last_used, getattr(owner, "name", "")) for pane, owner in zip(hidden, owners)}
    reclaimed = []
    for pane_id in doomed:
        last_used, owner_name = snapshot[pane_id]
        if not _still_parked(tmux, pane_id, last_used, owner_name, pins_file):
            continue  # taken, moved, used or pinned since the snapshot; the scan above may have been slow
        try:
            tmux.run("kill-pane", "-t", pane_id)
        except TmuxError:
            pass  # the pane vanished since it was listed
        reclaimed.append(pane_id)
    return reclaimed


def _agent_has_job(table: ProcessTable, pane_pid: int) -> bool:
    """True when an agent under the pane's runner has a child of its own (a background job, a tool's shell, a helper).

    The runner's child is the agent CLI itself, so the agent alone does not count: an idle agent with no children
    must stay reclaimable, or a permanent process would keep its pane forever.
    """
    return any(table.get(agent) for agent in table.get(pane_pid, ()))


def _descendants(table: ProcessTable, pid: int) -> set[int]:
    """Every process below ``pid`` in the table, at any depth."""
    found: set[int] = set()
    todo = [pid]
    while todo:
        for child in table.get(todo.pop(), ()):
            if child not in found:
                found.add(child)
                todo.append(child)
    return found


def _still_parked(tmux: Tmux, pane_id: str, last_used: int, owner_name: str, pins_file: Path) -> bool:
    """Re-read a pane and the pins file just before reclaim kills the pane. False when it is now the centre or a side
    pane, has moved to the main window, was used again since the snapshot, or its conversation is pinned now."""
    opt = tmux.names.opt
    if any(_session_option(tmux, opt(name)) == pane_id for name in ("center", "left", "right")):
        return False
    main_window = _session_option(tmux, opt("win"))
    pane = next((p for p in _session_panes(tmux) if p.pane_id == pane_id), None)
    if pane is None or pane.window_id == main_window or pane.last_used != last_used:
        return False
    return not (pane.conv_id and (owner_name, pane.conv_id) in load_pins(pins_file))


def capture_screen(tmux: Tmux, pane_id: str) -> str:
    """The visible screen of ``pane_id`` with its escape sequences, or "" when it cannot be read."""
    try:
        return tmux.run("capture-pane", "-p", "-e", "-t", pane_id, raw=True)
    except TmuxError:
        return ""


def _session_number(tmux: Tmux, name: str) -> float | None:
    text = _session_option(tmux, name)
    return float(text) if text.isdigit() else None


def last_input_time(tmux: Tmux, now: float) -> float:
    """Epoch seconds of the latest client input the desk has seen.

    The newest ``client_activity`` of any attached client is merged into a session option, so the time survives the
    client's detach. The first look with no stored time starts the clock at ``now``. Raises TmuxError without a session.
    """
    name = tmux.names.opt("input")
    stored = _session_number(tmux, name)
    try:
        activity = tmux.run("list-clients", "-F", "#{client_activity}")
    except TmuxError:
        activity = ""
    seen = max((float(text) for text in activity.split() if text.isdigit()), default=0.0)
    latest = max(now if stored is None else stored, seen)
    if stored is None or latest != stored:
        tmux.run("set-option", "-t", tmux.names.session, name, str(int(latest)))
    return latest


def _centre_idle(owner: Provider, conv_id: str, children: Callable[[], ProcessTable | None] | None) -> LiveSession | None:
    """The live state of the centre's conversation when it is idle (grey) with no child process; else None.

    An unreadable process table counts as a child, so the pane is kept.
    """
    state = owner.live_states().get(conv_id)
    if state is None or state.status != RUN_IDLE:
        return None
    if state.pid is not None:
        table = (process_children if children is None else children)()
        if table is None or state.pid in table:
            return None
    return state


def reclaim_centre_pane(
    tmux: Tmux,
    provider: Provider,
    idle_ttl: float,
    providers: Mapping[str, Provider] | None = None,
    pins_file: Path | None = None,
    children: Callable[[], ProcessTable | None] | None = None,
) -> bool:
    """Kill the centre's conversation pane when it is due by the rule of ``reclaim_hidden``; True when it did.

    The centre is due when it runs a known conversation that is idle (grey), has no child process, is not pinned, and has
    been idle for ``idle_ttl`` minutes, timed from the later of the status change and when it was put in view (its
    ``last_used``). The idle cap does not count it, and ``idle_ttl`` 0 turns it off. Before the kill the pane is read
    again (``_still_centre``). The caller puts a transcript viewer in the centre afterwards.
    """
    if idle_ttl <= 0:
        return False
    center = _session_option(tmux, tmux.names.opt("center"))
    pane = next((each for each in _session_panes(tmux) if center and each.pane_id == center), None)
    if pane is None or pane.dead or pane.viewer or not pane.conv_id or pane.last_used <= 0:
        return False  # no conversation yet, or a viewer, which runs none
    desk = dict(providers) if providers is not None else {getattr(provider, "name", ""): provider}
    owner = desk.get(pane.provider, provider)
    state = _centre_idle(owner, pane.conv_id, children)
    if state is None:
        return False
    if (getattr(owner, "name", ""), pane.conv_id) in load_pins(pins_path() if pins_file is None else pins_file):
        return False
    candidate = HiddenPane(center, RUN_IDLE, float(pane.last_used), state.status_since, age_rule=owner.reports_status_since)
    if not _centre_due(candidate, owner, idle_ttl, time.time()):
        return False
    snapshot = (pane.conv_id, pane.last_used, getattr(owner, "name", ""))
    if not _still_centre(tmux, center, snapshot, owner, idle_ttl, pins_file, children):
        return False
    _kill_pane(tmux, center)
    return True


def _centre_due(candidate: HiddenPane, owner: Provider, idle_ttl: float, now: float) -> bool:
    """The age rule for the centre: its provider reports status times, and it has been idle and out of view for ``idle_ttl``
    minutes, timed from the later of the two. A provider without status times is never reclaimed from the centre."""
    return owner.reports_status_since and now - _parked_since(candidate) >= idle_ttl * 60


def _still_centre(
    tmux: Tmux,
    center: str,
    snapshot: tuple[str, int, str],
    owner: Provider,
    idle_ttl: float,
    pins_file: Path | None,
    children: Callable[[], ProcessTable | None] | None,
) -> bool:
    """Read the centre again just before ``reclaim_centre_pane`` kills it. False unless it is still the same idle
    conversation in the same pane, past the age rule, not pinned, with no client input within ``idle_ttl`` and an input box
    seen empty.
    """
    conv_id, last_used, owner_name = snapshot
    if _session_option(tmux, tmux.names.opt("center")) != center:
        return False
    pane = next((each for each in _session_panes(tmux) if each.pane_id == center), None)
    if pane is None or pane.dead or pane.viewer or pane.conv_id != conv_id or pane.last_used != last_used:
        return False
    now = time.time()
    if now - last_input_time(tmux, now) < idle_ttl * 60:
        return False  # someone typed or clicked within the TTL
    if not input_box_empty(capture_screen(tmux, center), owner_name):
        return False  # unsent text, or a box this code cannot read
    if (owner_name, conv_id) in load_pins(pins_path() if pins_file is None else pins_file):
        return False  # pinned since the first look
    state = _centre_idle(owner, conv_id, children)
    if state is None:
        return False
    candidate = HiddenPane(center, RUN_IDLE, float(last_used), state.status_since, age_rule=owner.reports_status_since)
    return _centre_due(candidate, owner, idle_ttl, now)  # still past the TTL at the kill, not only at the first look


def auto_exit_due(now: float, idle_since: float, timeout: float = AUTO_EXIT_SECONDS) -> bool:
    """True when the desk has gone ``timeout`` seconds since ``idle_since`` with no live conversation pane and no input."""
    return now - idle_since >= timeout


def _live_viewer(tmux: Tmux) -> str | None:
    """Pane id of a live transcript viewer in this desk (shown or parked), or None."""
    for pane in _session_panes(tmux):
        if pane.viewer and not pane.dead:
            return pane.pane_id
    return None


def ensure_viewer(tmux: Tmux, command: str) -> str:
    """Pane id of the live transcript viewer; when there is none, a new one is made in a hidden window."""
    live = _live_viewer(tmux)
    if live is not None:
        return live
    pane_id = tmux.run("new-window", "-d", "-t", tmux.names.session, "-n", VIEWER_WINDOW, "-c", _format_literal(str(Path.home())),
                       "-P", "-F", "#{pane_id}", command)
    tmux.run("set-option", "-p", "-t", pane_id, tmux.names.opt("role"), VIEWER_ROLE)
    _configure_center_pane(tmux, pane_id)
    return pane_id


def restore_centre(tmux: Tmux, command: str, layout_path: Path | None = None) -> bool:
    """Put a viewer back in the centre slot when the centre pane has gone (killed, or its CLI exited without a return).

    The side panes go back to their saved widths (the default proportions without a saved layout) and the viewer
    takes the centre's columns. Returns True when it restored the slot. False when the centre is still there, the
    workspace is not built, or neither side pane is in the window.
    """
    try:
        meta = read_workspace_meta(tmux)
        panes = _window_panes(tmux, meta.window)
    except TmuxError:
        return False
    # Judged from the window, not from the centre option: a swap can land between the two reads. Any pane that is not
    # a side pane is the centre, so the slot is not empty.
    tool = _tool_pane_in(tmux, meta.window)
    if any(pane_id not in (meta.left, meta.right, tool) for pane_id in panes):
        return False
    sides = [side for side in SIDE_PANES if meta.pane(side) in panes]
    if not sides and not tool:
        return False
    window_w = _window_width(tmux, meta.window)
    bottom = meta.layout == LAYOUT_BOTTOM
    if window_w < (BOTTOM_MIN_COLUMNS if bottom else MIN_COLUMNS):
        return False
    saved = read_layout(layout_path) if layout_path is not None else SavedLayout()
    if bottom:
        left_w, _centre_w = bottom_layout_widths(window_w, saved)
        widths = {"left": left_w} if "left" in sides else {}
        if "right" in sides:
            widths["right"] = 0  # presence only: _settle sets the height
    else:
        left_w, _centre_w, right_w = layout_widths(window_w, saved)
        widths = _fit_widths(window_w, {side: (left_w if side == "left" else right_w) for side in sides})
    if tool:  # the viewer takes the centre's place left of the tool panel, which holds the right side
        argv = ["split-window", "-d", "-h", "-b", "-t", tool]
    elif bottom:
        # The viewer takes the top row beside the sidebar, or sits above the strip when the sidebar is hidden.
        if "left" in sides:
            argv = ["split-window", "-d", "-h", "-t", meta.left]
        else:
            argv = ["split-window", "-d", "-v", "-b", "-t", meta.right]
    else:
        # The viewer is split off the wider visible side, which has the columns for it; _settle then sizes all three panes.
        anchor = max(sides, key=lambda side: panes[meta.pane(side)].width)
        argv = ["split-window", "-d", "-h"]
        if anchor == "right":  # the viewer goes to the left of the right pane
            argv.append("-b")
        argv += ["-t", meta.pane(anchor)]
    argv += ["-c", _format_literal(str(Path.home())), "-P", "-F", "#{pane_id}", command]
    centre = tmux.run(*argv)
    for stale in _session_panes(tmux):  # a parked viewer is stateless: the new one replaces every other
        if stale.viewer and stale.pane_id != centre:
            try:
                tmux.run("kill-pane", "-t", stale.pane_id)
            except TmuxError:
                pass
    tmux.run("set-option", "-p", "-t", centre, tmux.names.opt("role"), VIEWER_ROLE)
    _configure_center_pane(tmux, centre)
    tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("center"), centre)
    _settle(tmux, replace(meta, center=centre), widths, window_w)
    return True


def return_to_viewer(tmux: Tmux, pane_id: str) -> bool:
    """Called by a centre runner whose CLI has exited. When its pane still holds the centre and a viewer is parked,
    the viewer takes the slot; the runner's pane moves to the viewer's old place and closes when the runner returns.

    Without a parked viewer nothing is swapped: the runner's pane closes and the sidebar's next check restores the
    viewer with the desk's own settings. The swap is conditional, so a switch made meanwhile is not undone.
    False when ``pane_id`` is not the centre.
    """
    if not pane_id or _session_option(tmux, tmux.names.opt("center")) != pane_id:
        return False
    viewer = _live_viewer(tmux)
    if viewer is None:
        return False
    center = tmux.names.opt("center")
    session = tmux.names.session
    # One tmux invocation, and the condition is read by tmux when it runs: the centre must still be this pane.
    tmux.run("if-shell", "-t", session, "-F", f"#{{==:#{{{center}}},{pane_id}}}",
             f"swap-pane -d -s {viewer} -t {pane_id} ; set-option -t {session} {center} {viewer}")
    return True


class TmuxBridge:
    """Used by the Left pane: moves the chosen conversation into the centre slot.

    Every conversation keeps running in its own hidden window. A switch parks the
    current centre pane there and swaps the chosen pane into the centre slot, so
    its process survives. Panes carry the ``conv``, ``provider`` and ``last_used`` user
    options so a later switch can find a conversation that is still running.

    In a viewer desk (``profile.viewer``) the centre shows the transcript viewer whenever no CLI
    runs there: ``switch`` to a conversation with no live pane only shows it, and ``resume`` starts its CLI.
    """

    def __init__(
        self,
        tmux: Tmux,
        state_path: Path,
        center_pane: str,
        provider: Provider | None = None,
        idle_cap: int = IDLE_CAP,
        profile: DeskProfile | None = None,
        layout_path: Path | None = None,
        interval: float | None = None,
        pane_idle_cap: int | None = None,
        provider_given: bool = True,
    ) -> None:
        self.tmux = tmux
        self.state_path = state_path
        self.center_pane = center_pane
        if provider is None:  # the desk's primary provider starts new sessions when none is named
            provider = profile.primary if profile is not None else get_provider()
        self.provider = provider
        self.idle_cap = idle_cap  # the cap this bridge reclaims by
        self.interval = interval  # what the viewer command names: only the values given on the command line
        self.pane_idle_cap = pane_idle_cap
        self.provider_given = provider_given
        self.profile = profile
        self.providers: Mapping[str, Provider] = (
            profile.providers if profile is not None else {self.provider.name: self.provider}
        )
        self.multi = profile is not None and profile.multi
        self.layout_path = layout_path  # the viewer's command passes it on
        self.viewer = profile is not None and profile.viewer
        self.query = ""  # body-search query of the conversation being switched to; the viewer shows its matching part

    def _provider(self, name: str | None) -> Provider:
        """The provider called ``name``; an empty or unknown name means the desk's primary provider."""
        return self.providers.get(name or "", self.provider)

    def _holds(self, pane: ConvPane, conv_id: str, provider: Provider) -> bool:
        """True when ``pane`` runs ``conv_id`` of ``provider``. A pane with no provider option counts only in a single-provider desk."""
        return pane.conv_id == conv_id and (pane.provider == provider.name or (not pane.provider and not self.multi))

    def _centre(self) -> str:
        return _session_option(self.tmux, self.tmux.names.opt("center")) or self.center_pane

    def _viewer_command(self) -> str:
        return viewer_command(self.state_path, self.interval, self.layout_path, self.provider,
                              self.tmux.socket, self.profile, idle_cap=self.pane_idle_cap,
                              provider_given=self.provider_given)

    def keep_centre(self) -> bool:
        """Viewer desks: put the viewer back when the centre pane has gone. True when it did; a no-op otherwise."""
        if not self.viewer:
            return False
        return restore_centre(self.tmux, self._viewer_command(), self.layout_path)

    def reclaim_centre(self, idle_ttl: float, pins_file: Path | None = None) -> bool:
        """The right pane's sweep: when the centre's idle conversation is due (``reclaim_centre_pane``), the transcript
        viewer takes its place, as in a viewer desk. True when the centre was reclaimed."""
        if not reclaim_centre_pane(self.tmux, self.provider, idle_ttl, providers=self.providers, pins_file=pins_file):
            return False
        restore_centre(self.tmux, self._viewer_command(), self.layout_path)
        return True

    def owns_centre(self, pane_id: str) -> bool:
        """True when ``pane_id`` is the centre pane now. A viewer checks its own pane before it acts on a key."""
        return bool(pane_id) and self._centre() == pane_id

    def switch(
        self,
        item: ConversationSummary | None,
        workspace: str,
        known_ids: list[str],
        provider: str | None = None,
    ) -> None:
        """Show ``item`` in the centre; with None, start a new session of ``provider`` (the primary one when None).

        In a viewer desk an ``item`` with no live pane here is only shown in the viewer; its CLI does not start.
        """
        if self.viewer:
            self.keep_centre()  # the centre may have gone since the last check: restore it before anything starts
            if item is not None:
                self._adopt_centre_id()  # a fresh session's id must be known before the live-pane lookup
                if self._live_pane(item) is None:
                    self._show(item, known_ids)
                    return
        self._change(item, workspace, known_ids, provider)

    def resume(self, item: ConversationSummary, known_ids: list[str]) -> None:
        """Swap in the live pane of ``item``, or start its CLI with ``resume``, and park the viewer."""
        self.keep_centre()
        self._change(item, item.workspace_path, known_ids, None)

    def _live_pane(self, item: ConversationSummary) -> ConvPane | None:
        """A live pane of this desk that runs ``item``, or None."""
        target = self._provider(item.provider)
        left, right = _session_option(self.tmux, self.tmux.names.opt("left")), _session_option(self.tmux, self.tmux.names.opt("right"))
        return next((pane for pane in _session_panes(self.tmux) if not pane.dead
                     and pane.pane_id not in (left, right) and self._holds(pane, item.conversation_id, target)), None)

    def _change(
        self,
        item: ConversationSummary | None,
        workspace: str,
        known_ids: list[str],
        provider: str | None = None,
    ) -> None:
        """Swap a CLI pane into the centre: the one already running ``item``, else a new one (started with resume or as a new session)."""
        if item is not None:
            conv_id = item.conversation_id
            recorded_workspace = item.workspace_path
            title = item.title
            target = self._provider(item.provider)
        else:
            target = self._provider(provider)
            conv_id = new_session_id(target)  # None for agy: the Right pane finds the id after launch
            recorded_workspace = workspace
            title = self.tmux.names.new_title
        cwd = existing_dir(recorded_workspace)
        now_ts = str(int(time.time()))

        current_center = self._centre()
        prev_active = read_active_state(self.state_path)
        panes = _session_panes(self.tmux)
        current = next((pane for pane in panes if pane.pane_id == current_center), None)
        if current is None and self.viewer:  # nothing to park or swap: refuse before a CLI is started in a hidden window
            raise TmuxError("the centre pane is gone and the viewer could not be restored; no conversation was started")
        current = self._adopt_fresh_id(current, prev_active)
        self._write_active(conv_id, recorded_workspace, title, known_ids, target)
        left = _session_option(self.tmux, self.tmux.names.opt("left"))
        right = _session_option(self.tmux, self.tmux.names.opt("right"))

        if conv_id is not None and current is not None and not current.dead and self._holds(current, conv_id, target):
            self.tmux.run("set-option", "-p", "-t", current_center, self.tmux.names.opt("last_used"), now_ts)
            self.tmux.run("select-pane", "-t", current_center)
            return

        match = None
        if conv_id is not None:
            match = next((pane for pane in panes if not pane.dead and self._holds(pane, conv_id, target)
                          and pane.pane_id not in (current_center, left, right)), None)
            if match is None:
                match = self._pending_pane(panes, (current_center, left, right), conv_id, target)
        if match is not None:
            new_center = match.pane_id
            if not match.conv_id:  # a pane left before its id was known: it runs this conversation from now on
                self.tmux.run("set-option", "-p", "-t", new_center, self.tmux.names.opt("conv"), conv_id)
                self.tmux.run("set-option", "-p", "-t", new_center, self.tmux.names.opt("provider"), target.name)
            self.tmux.run("set-option", "-p", "-t", new_center, self.tmux.names.opt("last_used"), now_ts)
        else:
            new_center = self._start_background_pane(conv_id, cwd, now_ts, target)

        self._park(current, current_center, now_ts)
        self._swap_into_centre(new_center, current_center)
        self.center_pane = new_center
        if current is not None and current.dead:
            self.tmux.run("kill-pane", "-t", current_center)
        self.tmux.run("select-pane", "-t", new_center)
        reclaim_hidden(self.tmux, self.provider, idle_ttl=0, idle_cap=self.idle_cap, providers=self.providers)

    def _pending_pane(self, panes: list[ConvPane], skip: tuple[str, ...], conv_id: str, provider: Provider) -> ConvPane | None:
        """The pane of ``provider`` left before its conversation id was known (``conv`` empty) whose process tree holds
        ``conv_id``: the agent there holds the conversation's presence lock, which ``live_states`` reports with its pid.

        Without this, opening the conversation would start a second agent for it. None when no such pane is found.
        """
        pending = [pane for pane in panes if not pane.dead and not pane.viewer and not pane.tool
                   and not pane.conv_id and pane.pid
                   and pane.pane_id not in skip and (pane.provider == provider.name or (not pane.provider and not self.multi))]
        live = provider.live_states().get(conv_id) if pending else None
        if live is None or live.pid is None:
            return None
        table = process_children()
        if table is None:
            return None
        return next((pane for pane in pending if live.pid in _descendants(table, pane.pid)), None)

    def _show(self, item: ConversationSummary, known_ids: list[str]) -> None:
        """Show ``item`` in the viewer: the viewer takes the centre slot and no CLI starts."""
        target = self._provider(item.provider)
        now_ts = str(int(time.time()))
        current_center = self._centre()
        prev_active = read_active_state(self.state_path)
        current = next((pane for pane in _session_panes(self.tmux) if pane.pane_id == current_center), None)
        current = self._adopt_fresh_id(current, prev_active)
        self._write_active(item.conversation_id, item.workspace_path, item.title, known_ids, target)
        if current is not None and current.viewer and not current.dead:
            return  # the viewer already holds the centre and follows the state file
        viewer = ensure_viewer(self.tmux, self._viewer_command())
        self._park(current, current_center, now_ts)
        self._swap_into_centre(viewer, current_center)
        self.center_pane = viewer
        if current is not None and current.dead:
            self.tmux.run("kill-pane", "-t", current_center)
        self.tmux.run("select-pane", "-t", viewer)
        reclaim_hidden(self.tmux, self.provider, idle_ttl=0, idle_cap=self.idle_cap, providers=self.providers)

    def _swap_into_centre(self, pane_id: str, current_center: str) -> None:
        """Swap ``pane_id`` into the centre slot and name it the centre. In a viewer desk both go in one tmux call, so the
        sidebar's centre check never sees the swap without the new centre id; other desks keep their two calls."""
        swap = ["swap-pane", "-d", "-s", pane_id, "-t", current_center]
        name = ["set-option", "-t", self.tmux.names.session, self.tmux.names.opt("center"), pane_id]
        if self.viewer:
            self.tmux.run(*swap, ";", *name)
        else:
            self.tmux.run(*swap)
            self.tmux.run(*name)

    def _adopt_centre_id(self) -> None:
        """Stamp the centre pane with the id of a fresh session whose id the Right pane has written to the state file."""
        current_center = self._centre()
        current = next((pane for pane in _session_panes(self.tmux) if pane.pane_id == current_center), None)
        self._adopt_fresh_id(current, read_active_state(self.state_path))

    def _adopt_fresh_id(self, current: ConvPane | None, prev_active: ActiveState | None) -> ConvPane | None:
        """A fresh session gets its id from the Right pane after it starts; remember it on the centre pane it runs in.

        Only when that pane is of the same provider or has none: a pane of another CLI keeps its own provider.
        The viewer never takes an id. Returns the pane, updated when it was stamped.
        """
        if prev_active is None or not prev_active.conversation_id or current is None or current.viewer or current.conv_id:
            return current
        owner = self._provider(prev_active.provider)
        if current.provider and current.provider != owner.name:
            return current
        self.tmux.run("set-option", "-p", "-t", current.pane_id, self.tmux.names.opt("conv"), prev_active.conversation_id)
        self.tmux.run("set-option", "-p", "-t", current.pane_id, self.tmux.names.opt("provider"), owner.name)
        return replace(current, conv_id=prev_active.conversation_id, provider=owner.name)

    def _park(self, current: ConvPane | None, current_center: str, now_ts: str) -> None:
        """The pane being left was in use until now; its stamp starts the hidden grace period. The viewer is never stamped."""
        if current is not None and not current.dead and not current.viewer:
            self.tmux.run("set-option", "-p", "-t", current_center, self.tmux.names.opt("last_used"), now_ts)

    def _write_active(self, conv_id: str | None, workspace: str, title: str, known_ids: list[str], target: Provider) -> None:
        write_active_state(
            ActiveState(
                conversation_id=conv_id,
                workspace_path=workspace,
                title=title,
                launched_at=now_iso(),
                known_ids=tuple(known_ids),
                provider=target.name,
                query=self.query,
            ),
            self.state_path,
        )

    def _start_background_pane(self, conv_id: str | None, cwd: str, now_ts: str, provider: Provider) -> str:
        bg_name = f"conv-{conv_id[:8]}" if conv_id else "conv-new"
        pane_id = self.tmux.run("new-window", "-d", "-t", self.tmux.names.session, "-n", _format_literal(bg_name),
                                "-c", _format_literal(cwd),
                                "-P", "-F", "#{pane_id}",
                                center_command(conv_id, cwd, provider=provider, socket=self.tmux.socket,
                                               profile=self.profile))
        # last_used marks the pane as set up (reclaim skips panes without it), so it is written after the identity.
        self.tmux.run("set-option", "-p", "-t", pane_id, self.tmux.names.opt("conv"), conv_id or "")
        self.tmux.run("set-option", "-p", "-t", pane_id, self.tmux.names.opt("provider"), provider.name)
        self.tmux.run("set-option", "-p", "-t", pane_id, self.tmux.names.opt("last_used"), now_ts)
        _configure_center_pane(self.tmux, pane_id)
        return pane_id


def _center_argv(provider: Provider, conv_id: str | None) -> list[str]:
    """argv for one centre run, decided at each start: resume a known conversation, or start a new one under its id.

    A provider with its own session id (``needs_discovery`` False) gets ``new_argv(conv_id)`` only while the
    conversation has no transcript file, because reusing a session id is refused once the session exists. The file is
    looked up by id, so an old conversation outside the provider's recent list still resumes.
    """
    if not conv_id:
        return provider.new_argv(None)
    if provider.needs_discovery:
        return provider.resume_argv(conv_id)
    transcript = provider.transcript_path(conv_id)
    known = transcript is not None and transcript.is_file()
    return provider.resume_argv(conv_id) if known else provider.new_argv(conv_id)


def run_center_runner(
    conv_id: str | None,
    cwd: str,
    runner: Callable[..., object] = subprocess.run,
    read_line: Callable[[], str] | None = None,
    provider: Provider | None = None,
    after_exit: Callable[[], object] | None = None,
    detach: Callable[[], object] | None = None,
) -> int:
    """Run the provider's CLI in the centre pane; when it exits, wait for Enter and start it again.

    With ``after_exit`` (a viewer desk) there is no restart: the function calls it once the CLI has exited and returns,
    so the viewer can take the centre back and this pane closes. Ctrl+C at the Enter prompt calls ``detach`` and the
    prompt keeps waiting, so the pane and its runner survive it.
    """
    provider = get_provider() if provider is None else provider
    workdir = existing_dir(cwd)
    env = provider.child_env()
    read = read_line or sys.stdin.readline
    while True:
        argv = _center_argv(provider, conv_id)  # re-decided on each start: a session that now exists is resumed
        try:
            runner(argv, cwd=workdir, env=env, check=False)
        except FileNotFoundError:
            print(f"{provider.name} not found in PATH", flush=True)
        except KeyboardInterrupt:
            pass
        if after_exit is not None:
            after_exit()
            return 0
        print(f"\n[{provider.name} exited - select a conversation on the left or press Enter to restart]", flush=True)
        while True:
            try:
                if not read():
                    return 0
                break
            except KeyboardInterrupt:  # Ctrl+C here is not an exit: detach the client that sent it and keep waiting
                if detach is not None:
                    detach()
