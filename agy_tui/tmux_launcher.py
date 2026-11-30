"""Single-window tmux workspace: Left sidebar | centre agy session | Right context monitor.

Everything runs on a private tmux socket (``tmux -L agy-tui``), so the user's
``~/.tmux.conf`` and any other tmux sessions are never touched.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from .active_state import ActiveState, now_iso, read_active_state, write_active_state
from .data import ConversationSummary, agy_env, existing_dir, load_conversations
from .layout_store import SavedLayout, clear_layout, read_layout, with_widths, write_layout
from .ui import RESIZE_STEP

TMUX_SOCKET = "agy-tui"
SESSION_NAME = "agy-desktop"
PANE_ENV = "AGY_TUI_IN_TMUX"
LEFT_PCT = 26
RIGHT_PCT = 26
SIDE_MIN = 24
CENTER_MIN = 20
MIN_COLUMNS = 2 * SIDE_MIN + CENTER_MIN + 2  # two separator columns
NEW_TITLE = "new agy session"
MAX_BG_CONVERSATIONS = 8  # conversations kept running in hidden windows besides the centre

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]
RESIZE_DIRECTIONS = ("L", "R", "U", "D")
SIDE_PANES = ("left", "right")
STATUS_HINT = "F2/M-1 Sidebar · F3/M-2 Context · F4/M-0 Zen"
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


def self_command() -> list[str]:
    """Interpreter plus the bin wrapper, so pane commands do not depend on the caller's cwd."""
    return [sys.executable, str(project_root() / "bin" / "agy-tui")]


def pane_shell_command(args: Sequence[str]) -> str:
    """Shell string for ``tmux split-window`` / ``respawn-pane``; marks the pane as tmux-owned."""
    return shlex.join(["env", f"{PANE_ENV}=1", *self_command(), *args])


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


def sidebar_args(
    state_path: Path,
    center_pane: str,
    interval: float,
    layout_path: Path | None = None,
    workspaces_path: Path | None = None,
) -> list[str]:
    args = _with_layout_file([
        "--pane", "left",
        "--state-file", str(state_path),
        "--center-pane", center_pane,
        "--interval", f"{interval:g}",
    ], layout_path)
    return _with_workspaces_file(args, workspaces_path)


def right_args(state_path: Path, interval: float, layout_path: Path | None = None) -> list[str]:
    return _with_layout_file(
        ["--pane", "right", "--state-file", str(state_path), "--interval", f"{interval:g}"],
        layout_path,
    )


def center_args(conv_id: str | None, cwd: str) -> list[str]:
    args = ["--center-runner"]
    if conv_id:
        args += ["--conv", conv_id]
    return [*args, "--cwd", cwd]


def center_command(conv_id: str | None, cwd: str) -> str:
    return pane_shell_command(center_args(conv_id, cwd))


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


def _default_runner(argv: list[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(argv, capture_output=True, text=True, check=False)


class Tmux:
    """Thin wrapper that always addresses the private agy-tui socket."""

    def __init__(self, runner: Runner | None = None, socket: str = TMUX_SOCKET) -> None:
        self.socket = socket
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

    def has_session(self, name: str = SESSION_NAME) -> bool:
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
    session: str = SESSION_NAME,
    layout_path: Path | None = None,
) -> tuple[int, int, int]:
    """Set the three panes back to the default 26% / 48% / 26% widths; returns the new widths.

    Panes are matched by left edge, so the sidebar, centre and monitor are resized
    whatever their pane ids are. Left and right are set first so the centre
    absorbs the remainder and lands exactly on its target width. A given
    ``layout_path`` is cleared too, so the defaults stick on the next launch.
    """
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


def save_current_tmux_widths(
    tmux: Tmux,
    layout_path: Path | None,
    meta: WorkspaceMeta | None = None,
    window_w: int | None = None,
) -> bool:
    """Persist the side-pane widths currently on screen; returns True when they were saved.

    Nothing is written unless all three panes are in the main window (a
    collapsed side pane has no width worth keeping) and the terminal is wide
    enough for the layout. Standalone deltas already stored are preserved.
    """
    if layout_path is None:
        return False
    meta = meta or read_workspace_meta(tmux)
    panes = _window_panes(tmux, meta.window)
    if not {meta.left, meta.center, meta.right} <= panes.keys():
        return False
    window_w = _window_width(tmux, meta.window) if window_w is None else window_w
    if window_w < MIN_COLUMNS:
        return False
    left_w = panes[meta.left].width
    right_w = panes[meta.right].width
    centre_w = window_w - left_w - right_w - 2
    if not layout_path.exists() and layout_widths(window_w) == (left_w, centre_w, right_w):
        return False  # the defaults are already in force and nothing is saved: keep it that way
    existing = read_layout(layout_path)
    if layout_path.exists() and (existing.left_width, existing.right_width) == (left_w, right_w):
        return False
    write_layout(with_widths(existing, left_w, right_w), layout_path)
    return True


def apply_saved_tmux_widths(
    tmux: Tmux,
    layout_path: Path | None,
    meta: WorkspaceMeta | None = None,
    window_w: int | None = None,
) -> tuple[int, int, int] | None:
    """Re-apply saved side-pane widths after an outer terminal resize; returns the new widths or None."""
    meta = meta or read_workspace_meta(tmux)
    panes = _window_panes(tmux, meta.window)
    if not {meta.left, meta.center, meta.right} <= panes.keys():
        return None
    window_w = _window_width(tmux, meta.window) if window_w is None else window_w
    if window_w < MIN_COLUMNS:
        return None
    saved = read_layout(layout_path) if layout_path is not None else SavedLayout()
    if saved.left_width is None and saved.right_width is None:
        if meta.win_w is not None and meta.win_w != window_w:
            tmux.run("set-option", "-t", SESSION_NAME, "@agy_win_w", str(window_w))
        return None
    left_w, centre_w, right_w = layout_widths(window_w, saved)
    if meta.win_w != window_w:
        tmux.run("set-option", "-t", SESSION_NAME, "@agy_win_w", str(window_w))
    if (panes[meta.left].width, panes[meta.right].width) == (left_w, right_w):
        return left_w, centre_w, right_w
    tmux.run("resize-pane", "-t", meta.left, "-x", str(left_w))
    tmux.run("resize-pane", "-t", meta.right, "-x", str(right_w))
    tmux.run("resize-pane", "-t", meta.center, "-x", str(centre_w))
    tmux.run("set-option", "-t", SESSION_NAME, "@agy_left_w", str(left_w))
    tmux.run("set-option", "-t", SESSION_NAME, "@agy_right_w", str(right_w))
    return left_w, centre_w, right_w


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
    right_w: int
    win_w: int | None = None

    def pane(self, side: str) -> str:
        return self.left if side == "left" else self.right

    def saved_width(self, side: str) -> int:
        return self.left_w if side == "left" else self.right_w


@dataclass(frozen=True)
class PaneInfo:
    width: int
    active: bool


WORKSPACE_OPTIONS = ("@agy_win", "@agy_left", "@agy_center", "@agy_right", "@agy_left_w", "@agy_right_w")


def read_workspace_meta(tmux: Tmux) -> WorkspaceMeta:
    """All workspace options in one tmux call; an unset option is a clear error naming the first one missing."""
    options = (*WORKSPACE_OPTIONS, "@agy_win_w")
    fmt = "\t".join("#{" + name + "}" for name in options)
    # raw keeps empty edge fields, which run() would otherwise strip and shift the rest.
    fields = tmux.run("display-message", "-p", "-t", SESSION_NAME, fmt, raw=True).split("\t")
    values = dict(zip(options, fields + [""] * len(options)))
    for name in WORKSPACE_OPTIONS:
        if not values[name]:
            raise TmuxError(f"workspace option {name} is not set; start the workspace with agy-tui")
    raw_win_w = values["@agy_win_w"]
    return WorkspaceMeta(
        window=values["@agy_win"],
        left=values["@agy_left"],
        center=values["@agy_center"],
        right=values["@agy_right"],
        left_w=int(values["@agy_left_w"]),
        right_w=int(values["@agy_right_w"]),
        win_w=int(raw_win_w) if raw_win_w.isdigit() else None,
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


def _settle(tmux: Tmux, meta: WorkspaceMeta, widths: dict[str, int], window_w: int) -> None:
    """Give each visible side pane its width and the centre whatever remains."""
    for side in SIDE_PANES:
        if side in widths:
            tmux.run("resize-pane", "-t", meta.pane(side), "-x", str(widths[side]))
    centre = window_w - sum(widths.values()) - len(widths)
    tmux.run("resize-pane", "-t", meta.center, "-x", str(max(1, centre)))


def _collapse(tmux: Tmux, meta: WorkspaceMeta, side: str, panes: dict[str, PaneInfo], window_w: int) -> None:
    pane = meta.pane(side)
    width = panes[pane].width
    tmux.run("set-option", "-t", SESSION_NAME, f"@agy_{side}_w", str(width))
    if panes[pane].active:
        tmux.run("select-pane", "-t", meta.center)
    kept = {other: panes[meta.pane(other)].width for other in SIDE_PANES
            if other != side and meta.pane(other) in panes}
    # No -t: the break keeps the main window active, and -d keeps focus where it is.
    tmux.run("break-pane", "-d", "-s", pane, "-n", f"hidden-{side}")
    _settle(tmux, meta, kept, window_w)


def _expand(tmux: Tmux, meta: WorkspaceMeta, sides: list[str], panes: dict[str, PaneInfo], window_w: int) -> None:
    visible = [side for side in SIDE_PANES if meta.pane(side) in panes and side not in sides]
    wanted = {side: meta.saved_width(side) for side in SIDE_PANES if side in sides}
    wanted.update({side: panes[meta.pane(side)].width for side in visible})  # on-screen panes keep their width
    widths = _fit_widths(window_w, {side: wanted[side] for side in SIDE_PANES if side in wanted}, fixed=visible)
    for side in sides:
        argv = ["join-pane", "-d", "-h"]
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
    """
    if target not in (*SIDE_PANES, "zen"):
        raise ValueError(f"unknown pane target: {target!r}")
    meta = read_workspace_meta(tmux)
    panes = _window_panes(tmux, meta.window)
    window_w = _window_width(tmux, meta.window)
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
        tmux.run("set-option", "-t", SESSION_NAME, "status", "off")
        return
    tmux.run("set-option", "-t", SESSION_NAME, "status", "on")
    left_text = "#[reverse] ◀ Sidebar #[noreverse] " if left_hidden else " [« Left] "
    right_text = "#[reverse] Context ▶ #[noreverse]" if right_hidden else " [Right »] "
    tmux.run("set-option", "-t", SESSION_NAME, "status-left", left_text)
    tmux.run("set-option", "-t", SESSION_NAME, "status-right", right_text)


def tmux_available() -> bool:
    return shutil.which("tmux") is not None


def kill_workspace(tmux: Tmux) -> bool:
    """Shut down the private agy-tui tmux server (all panes and background sessions)."""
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
    interval: float,
    layout_path: Path | None = None,
    workspaces_path: Path | None = None,
) -> WorkspacePanes:
    """Create the detached session with three panes and return their ids.

    The sidebar is created as a placeholder and respawned last, once the centre
    pane id exists, because its command needs that id. Saved widths from
    ``layout_path`` (when given) replace the default proportions. ``workspaces_path``
    is handed to the sidebar so its workspace list matches the saved preferences.
    """
    saved = read_layout(layout_path) if layout_path is not None else None
    left_w, _center_w, right_w = layout_widths(cols, saved)
    home = str(Path.home())
    left = tmux.run("new-session", "-d", "-s", SESSION_NAME, "-x", str(cols), "-y", str(rows),
                    "-c", home, "-P", "-F", "#{pane_id}")
    try:
        tmux.run("set-option", "-s", "escape-time", "10")
        tmux.run("set-option", "-s", "focus-events", "on")
        tmux.run("set-option", "-t", SESSION_NAME, "mouse", "on")
        tmux.run("set-option", "-t", SESSION_NAME, "status", "off")
        tmux.run("set-option", "-w", "-t", SESSION_NAME, "pane-border-style", "fg=brightblack")
        tmux.run("set-option", "-w", "-t", SESSION_NAME, "pane-active-border-style", "fg=cyan")
        _configure_status_bar(tmux)

        start = existing_dir(cwd)
        center = tmux.run("split-window", "-h", "-t", left, "-l", str(cols - left_w - 1), "-c", start,
                          "-P", "-F", "#{pane_id}", center_command(conv_id, start))
        tmux.run("set-option", "-p", "-t", center, "@agy_conv", conv_id or "")
        tmux.run("set-option", "-p", "-t", center, "@agy_last_used", str(int(time.time())))
        right = tmux.run("split-window", "-h", "-t", center, "-l", str(right_w), "-c", home,
                         "-P", "-F", "#{pane_id}",
                         pane_shell_command(right_args(state_path, interval, layout_path)))
        _record_workspace(tmux, left, center, right, left_w, right_w, win_w=cols)
        tmux.run("respawn-pane", "-k", "-t", left, "-c", home,
                 pane_shell_command(sidebar_args(state_path, center, interval, layout_path, workspaces_path)))
        _bind_toggles(tmux)
        tmux.run("select-pane", "-t", center)
    except BaseException:
        # A half-built session would be attached to on the next launch, so remove it before failing.
        _discard_session(tmux)
        raise
    return WorkspacePanes(left=left, center=center, right=right)


def _discard_session(tmux: Tmux) -> None:
    """Best-effort removal of the workspace session after a failed build; the original error still propagates."""
    try:
        tmux.run("kill-session", "-t", SESSION_NAME)
    except TmuxError:
        pass


def toggle_command(target: str, socket: str) -> str:
    """Shell command a tmux binding runs to collapse or expand a pane."""
    return shlex.join([*self_command(), "--toggle-pane", target, "--tmux-socket", socket])


def _configure_status_bar(tmux: Tmux) -> None:
    """Static status options; the text and on/off state are set by ``sync_collapsed_status``."""
    tmux.run("set-option", "-t", SESSION_NAME, "status-style", "bg=default,fg=default")
    tmux.run("set-option", "-t", SESSION_NAME, "status-justify", "centre")
    tmux.run("set-option", "-t", SESSION_NAME, "status-left-length", "40")
    tmux.run("set-option", "-t", SESSION_NAME, "status-right-length", "40")
    tmux.run("set-option", "-w", "-t", SESSION_NAME, "window-status-separator", "")
    # The window list is the only thing in the centre of the bar, so the hint lives there.
    # Hidden conversation windows stay blank so the hint is not repeated for each of them.
    tmux.run("set-option", "-w", "-t", SESSION_NAME, "window-status-format", "")
    tmux.run("set-option", "-w", "-t", SESSION_NAME, "window-status-current-format", STATUS_HINT)


def _record_workspace(
    tmux: Tmux,
    left: str,
    center: str,
    right: str,
    left_w: int,
    right_w: int,
    win_w: int | None = None,
) -> None:
    """Session user options that let later invocations find the panes and their last widths."""
    window = tmux.run("display-message", "-p", "-t", left, "#{window_id}")
    options: list[tuple[str, str]] = [
        ("@agy_win", window),
        ("@agy_left", left),
        ("@agy_center", center),
        ("@agy_right", right),
        ("@agy_left_w", str(left_w)),
        ("@agy_right_w", str(right_w)),
    ]
    if win_w is not None:
        options.append(("@agy_win_w", str(win_w)))
    for name, value in options:
        tmux.run("set-option", "-t", SESSION_NAME, name, value)


def _bind_toggles(tmux: Tmux) -> None:
    for key, target in TOGGLE_BINDINGS:
        tmux.run("bind-key", "-n", key, "run-shell", toggle_command(target, tmux.socket))


def initial_target(conversations: list[ConversationSummary]) -> tuple[str | None, str, str]:
    """Most recent conversation (or a fresh session in home): (conversation_id, workspace, title)."""
    if not conversations:
        return None, str(Path.home()), NEW_TITLE
    newest = conversations[0]
    return newest.conversation_id, newest.workspace_path, newest.title


def ensure_workspace(
    tmux: Tmux,
    cols: int,
    rows: int,
    interval: float,
    state_path: Path,
    layout_path: Path | None = None,
    workspaces_path: Path | None = None,
) -> bool:
    """Create the session unless it already exists. Returns True when something was created."""
    if tmux.has_session():
        return False
    conversations = load_conversations()
    conv_id, workspace, title = initial_target(conversations)
    write_active_state(
        ActiveState(
            conversation_id=conv_id,
            workspace_path=workspace,
            title=title,
            launched_at=now_iso(),
            known_ids=tuple(conv.conversation_id for conv in conversations),
        ),
        state_path,
    )
    create_workspace(tmux, cols, rows, conv_id, workspace, state_path, interval, layout_path, workspaces_path)
    return True


def attach_argv(socket: str = TMUX_SOCKET) -> list[str]:
    return ["tmux", "-L", socket, "attach-session", "-t", SESSION_NAME]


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


def _session_panes(tmux: Tmux) -> list[ConvPane]:
    out = tmux.run("list-panes", "-s", "-t", SESSION_NAME, "-F",
                   "#{pane_id}\t#{window_id}\t#{pane_dead}\t#{@agy_conv}\t#{@agy_last_used}")
    panes = []
    for line in out.splitlines():
        # run() strips the whole output, so trailing empty fields may be gone: pad them back.
        pane_id, window_id, dead, conv_id, last_used = (line.split("\t") + [""] * 5)[:5]
        panes.append(ConvPane(pane_id, window_id, dead == "1", conv_id, int(last_used) if last_used.isdigit() else 0))
    return panes


def _session_option(tmux: Tmux, name: str) -> str:
    """A session option such as ``@agy_center``; empty when it is not set."""
    try:
        return tmux.run("show-options", "-v", "-t", SESSION_NAME, name)
    except TmuxError:
        return ""


def _running_conversation_ids() -> set[str]:
    return {conv.conversation_id for conv in load_conversations() if conv.is_running}


class TmuxBridge:
    """Used by the Left pane: moves the chosen conversation into the centre slot.

    Every conversation keeps running in its own hidden window. A switch parks the
    current centre pane there and swaps the chosen pane into the centre slot, so
    its process survives. Panes carry ``@agy_conv`` and ``@agy_last_used`` user
    options so a later switch can find a conversation that is still running.
    """

    def __init__(self, tmux: Tmux, state_path: Path, center_pane: str) -> None:
        self.tmux = tmux
        self.state_path = state_path
        self.center_pane = center_pane

    def switch(self, item: ConversationSummary | None, workspace: str, known_ids: list[str]) -> None:
        if item is not None:
            conv_id = item.conversation_id
            recorded_workspace = item.workspace_path
            title = item.title
        else:
            conv_id = None
            recorded_workspace = workspace
            title = NEW_TITLE
        cwd = existing_dir(recorded_workspace)
        now_ts = str(int(time.time()))

        current_center = _session_option(self.tmux, "@agy_center") or self.center_pane
        prev_active = read_active_state(self.state_path)
        panes = _session_panes(self.tmux)
        current = next((pane for pane in panes if pane.pane_id == current_center), None)
        if prev_active is not None and prev_active.conversation_id and current is not None and not current.conv_id:
            # A fresh session gets its id from the Right pane after it starts; remember it on the pane.
            self.tmux.run("set-option", "-p", "-t", current_center, "@agy_conv", prev_active.conversation_id)
            current = replace(current, conv_id=prev_active.conversation_id)

        write_active_state(
            ActiveState(
                conversation_id=conv_id,
                workspace_path=recorded_workspace,
                title=title,
                launched_at=now_iso(),
                known_ids=tuple(known_ids),
            ),
            self.state_path,
        )
        left = _session_option(self.tmux, "@agy_left")
        right = _session_option(self.tmux, "@agy_right")
        main_window = _session_option(self.tmux, "@agy_win")

        if conv_id is not None and current is not None and not current.dead and current.conv_id == conv_id:
            self.tmux.run("set-option", "-p", "-t", current_center, "@agy_last_used", now_ts)
            self.tmux.run("select-pane", "-t", current_center)
            return

        target = None
        if conv_id is not None:
            target = next((pane for pane in panes if not pane.dead and pane.conv_id == conv_id
                           and pane.pane_id not in (current_center, left, right)), None)
        if target is not None:
            new_center = target.pane_id
            self.tmux.run("set-option", "-p", "-t", new_center, "@agy_last_used", now_ts)
        else:
            new_center = self._start_background_pane(conv_id, cwd, now_ts)

        if current is not None and not current.dead:
            # The pane being left was in use until now; stamp it so eviction does not see it as stale.
            self.tmux.run("set-option", "-p", "-t", current_center, "@agy_last_used", now_ts)
        self.tmux.run("swap-pane", "-d", "-s", new_center, "-t", current_center)
        self.tmux.run("set-option", "-t", SESSION_NAME, "@agy_center", new_center)
        self.center_pane = new_center
        if current is not None and current.dead:
            self.tmux.run("kill-pane", "-t", current_center)
        self.tmux.run("select-pane", "-t", new_center)
        self._evict_stale(keep={new_center, left, right}, main_window=main_window)

    def _start_background_pane(self, conv_id: str | None, cwd: str, now_ts: str) -> str:
        bg_name = f"conv-{conv_id[:8]}" if conv_id else "conv-new"
        pane_id = self.tmux.run("new-window", "-d", "-t", SESSION_NAME, "-n", bg_name, "-c", cwd,
                                "-P", "-F", "#{pane_id}", center_command(conv_id, cwd))
        self.tmux.run("set-option", "-p", "-t", pane_id, "@agy_conv", conv_id or "")
        self.tmux.run("set-option", "-p", "-t", pane_id, "@agy_last_used", now_ts)
        return pane_id

    def _evict_stale(self, keep: set[str], main_window: str) -> None:
        """Kill the stalest hidden conversation panes beyond ``MAX_BG_CONVERSATIONS``.

        Conversations agy is not running go first, then least recently used. The
        centre and the side panes (even when collapsed into hidden windows) are kept.
        """
        hidden = [pane for pane in _session_panes(self.tmux)
                  if pane.window_id != main_window and pane.pane_id not in keep]
        excess = len(hidden) - MAX_BG_CONVERSATIONS
        if excess <= 0:
            return
        running = _running_conversation_ids()
        hidden.sort(key=lambda pane: (pane.conv_id in running, pane.last_used))
        for pane in hidden[:excess]:
            self.tmux.run("kill-pane", "-t", pane.pane_id)


def run_center_runner(
    conv_id: str | None,
    cwd: str,
    runner: Callable[..., object] = subprocess.run,
    read_line: Callable[[], str] | None = None,
) -> int:
    """Run ``agy`` in the centre pane; when it exits, wait for Enter and start it again."""
    argv = ["agy", "-r", conv_id] if conv_id else ["agy"]
    workdir = existing_dir(cwd)
    env = agy_env()
    read = read_line or sys.stdin.readline
    while True:
        try:
            runner(argv, cwd=workdir, env=env, check=False)
        except FileNotFoundError:
            print("agy not found in PATH", flush=True)
        except KeyboardInterrupt:
            pass
        print("\n[agy exited - select a conversation on the left or press Enter to restart]", flush=True)
        if not read():
            return 0
