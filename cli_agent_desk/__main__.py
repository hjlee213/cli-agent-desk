"""Command-line entry point.

``desk-agy``                       tmux 3-pane workspace (attaches or creates it); standalone when tmux is unavailable
``desk-agy --standalone``          single-screen TUI, the provider's CLI runs inline
``desk-agy --pane left|right``     the tmux sidebar or context monitor (used inside the workspace)
``desk-agy --center-runner``       the centre pane's CLI wrapper (used inside the workspace)
``desk-agy --once [--pane ...]``   print one frame and exit (smoke testing)
``desk-agy --toggle-pane T``       collapse/expand the left or right pane, or zen (run by tmux bindings)
``desk-agy --tool-panel A``        show or hide the shell panel in the conversation's folder (toggle), or settle the layout
                                  after its shell exited (sync); run by the F8 key and the [>_] button.
                                  ``--tool-panel save`` keeps the widths after a border drag (bound by tmux).
``desk-agy --kill``                shut down the running desk-agy tmux workspace
``desk-agy --restart``             rebuild the running desk-agy workspace's own panes (sidebar, context, viewer),
                                  bindings and layout; agent CLIs keep running (with none running: start fresh)
``desk-agy --install-statusline``  print the statusLine entry that feeds the quota block

``desk-cli`` is the multi-provider desk: the conversations of every installed agent CLI in one list.
``desk-cli --set-default NAME`` saves the provider new sessions start with (``config.json``), then exits.

Every desk reads its settings from its own config.json and shows the transcript viewer first (see ``desk.py``).
``--settings`` changes them in a small screen, on any desk.

``--provider NAME`` picks the agent CLI (default: the registry default, see ``cli_agent_desk.providers``).
For ``desk-cli`` it picks the provider for new sessions in this run, and the list always shows every provider.
Without it, desk-cli uses the saved default when that CLI is installed, else the first installed CLI.
"""

from __future__ import annotations

import argparse
import math
import os
import shutil
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from . import __version__
from .active_state import DEFAULT_STATE_PATH, default_state_path
from .desk import (
    BRAND_ACCENT,
    CONFIG_FILE,
    DEFAULT_ACCENT,
    DESK_CLI_NAME,
    LAYOUT_BOTTOM,
    LAYOUT_COLUMNS,
    DeskProfile,
    desk_cli_config_dir,
    desk_cli_profile,
    installed_provider_names,
    read_settings,
    resolve_default_provider,
    single_desk,
    write_default_provider,
)
from .folder_browser import run_folder_browser
from .layout_store import DEFAULT_LAYOUT_PATH, default_layout_path
from .settings import run_settings
from .shortcuts import run_shortcuts
from .workspace_store import DEFAULT_WORKSPACES_PATH, default_workspaces_path
from .app import REFRESH_SECONDS, App, build_pane_snapshot, build_snapshot
from .tmux_launcher import (
    IDLE_CAP,
    IDLE_TTL_MINUTES,
    Tmux,
    TmuxBridge,
    TmuxError,
    attach_argv,
    attach_env,
    detach_pane_client,
    ensure_workspace,
    focused_pane_role,
    kill_workspace,
    return_to_viewer,
    running_agent_panes,
    running_tool_panes,
    run_center_runner,
    save_current_tmux_widths,
    stop_desk_panes,
    sync_tool,
    tmux_available,
    toggle_pane,
    toggle_tool_panel,
    tool_folder,
)
from .migrate import CONFLICT, FOREIGN, migrate_legacy_state
from .providers import DEFAULT_PROVIDER, Provider, get_provider, provider_names
from .statusline import install_instructions
from .ui import render_pane, render_screen

FALLBACK_SIZE = (120, 35)


def _requested_provider(argv: Sequence[str]) -> str:
    """Provider named by ``--provider`` in ``argv`` (the last one wins, as in argparse), else the default."""
    name = DEFAULT_PROVIDER
    for position, token in enumerate(argv):
        if token == "--provider" and position + 1 < len(argv):
            name = argv[position + 1]
        elif token.startswith("--provider="):
            name = token.partition("=")[2]
    return name


def _given(args: argparse.Namespace, name: str) -> bool:
    """True when ``name`` was named on the command line. ``args.given`` is set by ``main``; without it every value counts."""
    given = getattr(args, "given", None)
    return given is None or name in given


def _pane_value(args: argparse.Namespace, name: str) -> float | int | None:
    """The value of ``name`` for pane commands: only when it was named on the command line, so the panes read the rest from config.json."""
    return getattr(args, name) if _given(args, name) else None


def _saved_or(given: float | None, saved: float | None, default: float) -> float:
    """A value named on the command line, else the saved setting, else the built-in default."""
    if given is not None:
        return given
    return default if saved is None else saved


def _bin_name_for(argv: Sequence[str]) -> str:
    """Launcher name for help, ``--version`` and messages. It is needed before argparse has parsed ``--provider``."""
    try:
        return get_provider(_requested_provider(argv)).bin_name
    except ValueError:  # unknown provider: argparse reports the bad choice itself
        return get_provider().bin_name


def build_parser(bin_name: str | None = None, default_provider: str = DEFAULT_PROVIDER, *,
                 desk_cli: bool = False) -> argparse.ArgumentParser:
    bin_name = get_provider().bin_name if bin_name is None else bin_name
    parser = argparse.ArgumentParser(prog=bin_name, description="Three-pane launcher for agent CLI conversations.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--standalone", action="store_true", help="run the single-screen TUI instead of the tmux workspace")
    mode.add_argument("--pane", choices=("left", "right", "center"),
                      help="run one tmux pane (sidebar, context monitor, or the transcript viewer)")
    mode.add_argument("--center-runner", action="store_true",
                      help="run the agent CLI in the centre pane and wait for Enter when it exits")
    mode.add_argument("--toggle-pane", choices=("left", "right", "zen"),
                      help="collapse or expand a side pane, or both with zen, in the running workspace (bound to F2-F4 by tmux)")
    mode.add_argument("--tool-panel", choices=("toggle", "sync", "save"),
                      help="show or hide the shell panel (F8); put the layout right after its shell exited (sync); "
                           "save the widths after a border drag (bound to the mouse drag end)")
    mode.add_argument("--kill", action="store_true",
                      help=f"shut down the running {bin_name} tmux workspace and all its panes")
    mode.add_argument("--restart", action="store_true",
                      help=f"rebuild the running {bin_name} workspace's own panes and bindings; agent CLIs keep "
                           f"running (with none running, shut it down and launch a fresh one)")
    mode.add_argument("--gtk", action="store_true",
                      help="launch inside the touch-native GTK3+VTE terminal window")
    mode.add_argument("--install-statusline", action="store_true",
                      help="print the statusLine entry that feeds the quota block (settings are never edited)")
    if desk_cli:
        mode.add_argument("--set-default", metavar="NAME", choices=provider_names(),
                          help="save NAME as the provider new sessions start with, then exit")
    mode.add_argument("--settings", action="store_true",
                      help="change this desk's saved settings in a small screen (the , key or the Set button opens it inside the desk)")
    mode.add_argument("--folder-browser", nargs="?", const="", metavar="START", help=argparse.SUPPRESS)  # the add-workspace popup
    mode.add_argument("--shortcuts", nargs="?", const="", metavar="ROLE", help=argparse.SUPPRESS)  # the F1 help popup
    parser.add_argument("--once", action="store_true", help="print one rendered frame to stdout and exit")
    # Left None when not given, so the saved setting (config.json) or the built-in default applies
    parser.add_argument("--interval", type=float, default=None,
                        help="auto-refresh interval in seconds (default: the saved setting, else 60)")
    parser.add_argument("--idle-ttl", type=float, default=None,
                        help=f"reclaim a parked conversation idle for this many minutes (default: the saved setting, else {IDLE_TTL_MINUTES:g}; 0 = never by age)")
    parser.add_argument("--idle-cap", type=int, default=None,
                        help=f"keep at most this many parked idle conversations, longest idle reclaimed first (default: the saved setting, else {IDLE_CAP})")
    parser.add_argument("--layout", choices=(LAYOUT_COLUMNS, LAYOUT_BOTTOM), default=None,
                        help="where the context pane goes (default: the saved setting, else bottom); takes effect at the next start")
    parser.add_argument("--cols", type=int, help="frame width for --once (default: terminal width or 120)")
    parser.add_argument("--rows", type=int, help="frame height for --once (default: terminal height or 35)")
    provider_help = (
        "provider for new sessions in this run (default: the saved default, else the first installed CLI); "
        "the list shows every provider"
        if desk_cli else f"agent CLI to run (default: {default_provider})"
    )
    parser.add_argument("--provider", choices=provider_names(), default=None if desk_cli else default_provider,
                        help=provider_help)
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_PATH,
                        help="shared active-conversation JSON (default: active.json in the provider's state directory)")
    parser.add_argument("--center-pane", help="tmux pane id of the centre pane (required with --pane left)")
    parser.add_argument("--conv", help="conversation id for --center-runner (omit for a new session)")
    parser.add_argument("--back-to-viewer", action="store_true", help=argparse.SUPPRESS)  # --center-runner of a viewer desk
    parser.add_argument("--cwd", help="working directory for --center-runner")
    parser.add_argument("--layout-file", type=Path, default=DEFAULT_LAYOUT_PATH,
                        help="saved pane widths, kept across runs (default: layout.json in the provider's state directory)")
    parser.add_argument("--workspaces-file", type=Path, default=DEFAULT_WORKSPACES_PATH,
                        help="saved added/hidden workspaces JSON (default: workspaces.json in the provider's config directory)")
    parser.add_argument("--tmux-socket", default=None,
                        help="tmux socket for workspace commands (default: the provider's own socket)")
    parser.add_argument("--title", help="window title for --gtk")
    parser.add_argument("--font", help="Pango font description for --gtk (e.g. 'D2Coding 13')")
    parser.add_argument("--bg", help="background colour for --gtk (e.g. '#ffffff')")
    parser.add_argument("--fg", help="foreground colour for --gtk (e.g. '#000000')")
    parser.add_argument("--icon", help="window icon name for --gtk")
    parser.add_argument("--wm-class", help="window WM_CLASS for --gtk")
    parser.add_argument("--version", action="version", version=f"{bin_name} {__version__}")
    return parser


def _frame_size(args: argparse.Namespace) -> tuple[int, int]:
    default_cols, default_rows = shutil.get_terminal_size(FALLBACK_SIZE)
    return args.cols or default_cols, args.rows or default_rows


def _apply_provider_paths(args: argparse.Namespace, provider: Provider) -> None:
    """Point the default state, layout and workspace paths at the provider's own directories.

    The parser defaults are agy's paths, so a value still equal to one of them counts as unset.
    """
    if args.state_file == DEFAULT_STATE_PATH:
        args.state_file = default_state_path(provider)
    if args.layout_file == DEFAULT_LAYOUT_PATH:
        args.layout_file = default_layout_path(provider)
    if args.workspaces_file == DEFAULT_WORKSPACES_PATH:
        args.workspaces_file = default_workspaces_path(provider)


def launch_tmux_workspace(
    args: argparse.Namespace,
    tmux: Tmux | None = None,
    exec_fn: Callable[[str, list[str], dict[str, str]], None] = os.execvpe,
    profile: DeskProfile | None = None,
) -> bool:
    """Create the workspace if needed and replace this process with ``tmux attach``.

    Returns False when the workspace could not be created, so the caller can fall back.
    """
    cols, rows = _frame_size(args)
    provider = get_provider(args.provider)
    identity = provider if profile is None else profile
    tmux = tmux or Tmux(socket=args.tmux_socket, names=identity.tmux)
    try:
        ensure_workspace(tmux, cols, rows, _pane_value(args, "interval"), args.state_file, layout_path=args.layout_file,
                         workspaces_path=args.workspaces_file, provider=provider,
                         idle_ttl=_pane_value(args, "idle_ttl"), idle_cap=_pane_value(args, "idle_cap"), profile=profile,
                         provider_given=_given(args, "provider"))
    except (TmuxError, ValueError) as exc:
        print(f"{identity.bin_name}: tmux workspace unavailable ({exc}); starting standalone", file=sys.stderr)
        return False
    argv = attach_argv(socket=tmux.socket, session=tmux.names.session)
    exec_fn(argv[0], argv, attach_env())
    return True  # pragma: no cover - exec_fn replaces the process


def _migrate_state(provider: Provider) -> None:
    """Move the provider's files out of the pre-rename directories; a failure is reported, never fatal."""
    try:
        outcomes = migrate_legacy_state(provider)
    except OSError as exc:
        print(f"{provider.bin_name}: could not move old state ({exc}); the old directory is unchanged", file=sys.stderr)
        return
    for old, new, outcome in outcomes:
        if outcome == CONFLICT:
            print(f"{provider.bin_name}: {old} and {new} both hold data; left both alone, "
                  f"keep the one you need and remove the other", file=sys.stderr)
        elif outcome == FOREIGN:
            print(f"{provider.bin_name}: {old} is not a directory or links elsewhere; not moved to {new}",
                  file=sys.stderr)


def main(argv: Sequence[str] | None = None, *, desk: str | None = None) -> int:
    """Entry point of every launcher. ``desk`` names desk-cli; any other launcher runs a single-provider desk of its ``--provider``."""
    argv_list = list(sys.argv[1:] if argv is None else argv)
    multi = desk == DESK_CLI_NAME
    if multi:
        installed = installed_provider_names()
        if not installed:
            print(f"{DESK_CLI_NAME}: no agent CLI found on PATH (install claude or agy)", file=sys.stderr)
            return 1
        parser = build_parser(DESK_CLI_NAME, desk_cli=True)
    else:
        parser = build_parser(_bin_name_for(argv_list), _requested_provider(argv_list))
    args = parser.parse_args(argv_list)
    if multi:
        config_dir = desk_cli_config_dir()
        if args.set_default is not None:
            return _set_default(parser, args.set_default, installed, config_dir)
        if args.settings:
            return _settings_screen(installed, config_dir, single=False)
    else:
        provider = get_provider(args.provider)
        if args.settings:
            return _settings_screen([provider.name], provider.config_dir, single=True)
        config_dir = provider.config_dir
    saved = read_settings(config_dir)
    # Precedence: a value named on the command line > config.json > the built-in default.
    args.given = frozenset(name for name in ("interval", "idle_ttl", "idle_cap", "provider") if getattr(args, name) is not None)
    if multi:
        args.provider = resolve_default_provider(args.provider, installed, config_dir)  # --provider > saved default > first installed
        if args.provider not in installed:
            parser.error(f"--provider {args.provider}: its CLI is not installed (installed: {', '.join(installed)})")
        provider = get_provider(args.provider)
    args.interval = _saved_or(args.interval, saved.interval, REFRESH_SECONDS)
    args.idle_ttl = _saved_or(args.idle_ttl, saved.idle_ttl, IDLE_TTL_MINUTES)
    args.idle_cap = _saved_or(args.idle_cap, saved.idle_cap, IDLE_CAP)
    layout = args.layout or saved.layout or LAYOUT_BOTTOM
    if multi:
        profile = desk_cli_profile(default=args.provider, layout=layout, accent=saved.accent or DEFAULT_ACCENT)
    else:
        profile = single_desk(provider, layout=layout, accent=saved.accent or BRAND_ACCENT)
    if args.interval < 1:
        parser.error("--interval must be at least 1 second")
    if not math.isfinite(args.idle_ttl) or args.idle_ttl < 0:
        parser.error("--idle-ttl must be a finite number of minutes, 0 or more")
    if args.idle_cap < 0:
        parser.error("--idle-cap must be 0 or more")
    _apply_provider_paths(args, profile)
    if args.folder_browser is not None:  # the add-workspace popup: it only edits workspaces.json
        if not _stdin_is_tty():
            print(f"{profile.bin_name}: --folder-browser needs an interactive terminal", file=sys.stderr)
            return 1
        return run_folder_browser(args.folder_browser or None, args.workspaces_file)
    if args.shortcuts is not None:  # the F1 help popup: the role is the focused pane's unless the flag names one
        if not _stdin_is_tty():
            print(f"{profile.bin_name}: --shortcuts needs an interactive terminal", file=sys.stderr)
            return 1
        role = args.shortcuts or _focused_role(profile, args.tmux_socket)
        return run_shortcuts(role)
    # Only commands that open the workspace move state; pane, toggle, kill and one-frame runs only read it.
    if not multi and not (args.install_statusline or args.toggle_pane or args.tool_panel or args.kill
                          or args.center_runner or args.pane or args.once):
        _migrate_state(provider)

    if args.install_statusline:
        print("\n\n".join(install_instructions(each.name) for each in profile.providers.values()))
        return 0

    if args.toggle_pane:
        try:
            toggle_pane(Tmux(socket=args.tmux_socket, names=profile.tmux), args.toggle_pane)
        except (TmuxError, ValueError) as exc:
            print(f"{profile.bin_name}: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.tool_panel:
        tmux = Tmux(socket=args.tmux_socket, names=profile.tmux)
        folder = tool_folder(args.state_file)
        try:
            if args.tool_panel == "sync":
                sync_tool(tmux)
            elif args.tool_panel == "save":
                save_current_tmux_widths(tmux, args.layout_file)
            else:
                toggle_tool_panel(tmux, folder)
        except (TmuxError, ValueError) as exc:
            print(f"{profile.bin_name}: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.kill:
        if not tmux_available():
            print(f"{profile.bin_name}: tmux is not installed", file=sys.stderr)
            return 1
        try:
            stopped = kill_workspace(Tmux(socket=args.tmux_socket, names=profile.tmux))
        except TmuxError as exc:
            print(f"{profile.bin_name}: {exc}", file=sys.stderr)
            return 1
        print(f"{profile.bin_name}: workspace stopped" if stopped else f"{profile.bin_name}: no running workspace")
        return 0

    if args.restart:
        if os.environ.get(profile.tmux.in_tmux_env):
            print(
                f"{profile.bin_name}: cannot --restart from inside the workspace; "
                f"run '{profile.bin_name} --kill' first or run '{profile.bin_name} --restart' from an external terminal",
                file=sys.stderr,
            )
            return 1
        if not tmux_available():
            print(f"{profile.bin_name}: --restart requires tmux", file=sys.stderr)
            return 1
        if not _stdin_is_tty():
            print(f"{profile.bin_name}: --restart needs an interactive terminal", file=sys.stderr)
            return 1
        tmux = Tmux(socket=args.tmux_socket, names=profile.tmux)
        try:
            agents = (running_agent_panes(tmux) + running_tool_panes(tmux)) if tmux.has_session() else []
            if agents:  # the agent CLIs and the tool panels keep running; the launch below rebuilds only the desk's own panes
                stop_desk_panes(tmux)
                print(f"{profile.bin_name}: kept {len(agents)} running agent pane(s); rebuilding the desk panes")
            else:
                kill_workspace(tmux)
        except TmuxError as exc:
            print(f"{profile.bin_name}: {exc}", file=sys.stderr)
            return 1
        if launch_tmux_workspace(args, profile=profile):
            return 0
        return _run(App(interval=args.interval, layout_path=args.layout_file, workspaces_path=args.workspaces_file,
                        provider=provider, profile=profile, explicit=args.given))

    if args.center_runner:
        if args.back_to_viewer:  # the runner hands the centre back to the viewer when the CLI exits
            return run_center_runner(args.conv or None, args.cwd or str(Path.home()), provider=provider,
                                     after_exit=_returning_to_viewer(args, profile), detach=_detaching(args, profile))
        return run_center_runner(args.conv or None, args.cwd or str(Path.home()), provider=provider,
                                 detach=_detaching(args, profile))

    if args.gtk:
        if os.environ.get(profile.tmux.in_tmux_env):
            print(f"{profile.bin_name}: cannot --gtk from inside the workspace", file=sys.stderr)
            return 1
        child_args: list[str] = []
        if _pane_value(args, "interval") is not None:
            child_args += ["--interval", f"{args.interval:g}"]
        if _pane_value(args, "idle_ttl") is not None:
            child_args += ["--idle-ttl", f"{args.idle_ttl:g}"]
        if _pane_value(args, "idle_cap") is not None:
            child_args += ["--idle-cap", str(args.idle_cap)]
        # A single-provider desk's launcher names its own provider, so only a non-default one is passed on; desk-cli names what was given.
        if (args.provider != DEFAULT_PROVIDER) if profile.single else _given(args, "provider"):
            child_args += ["--provider", args.provider]
        if args.state_file != default_state_path(profile):
            child_args += ["--state-file", str(args.state_file)]
        if args.layout_file != default_layout_path(profile):
            child_args += ["--layout-file", str(args.layout_file)]
        if args.workspaces_file != default_workspaces_path(profile):
            child_args += ["--workspaces-file", str(args.workspaces_file)]
        if args.tmux_socket is not None:
            child_args += ["--tmux-socket", args.tmux_socket]
        from .gtk_host import launch_gtk_host
        try:
            return launch_gtk_host(
                app_args=child_args,
                title=args.title,
                font=args.font,
                bg=args.bg,
                fg=args.fg,
                icon=args.icon,
                wm_class=args.wm_class,
                provider=profile,
            )
        except RuntimeError as exc:
            print(f"{profile.bin_name}: {exc}", file=sys.stderr)
            return 1

    if args.pane:
        if args.once:
            cols, rows = _frame_size(args)
            state = build_pane_snapshot(args.pane, args.interval, args.state_file,
                                        workspaces_path=args.workspaces_file, provider=provider, profile=profile)
            sys.stdout.write(render_pane(args.pane, state, cols, rows) + "\n")
            return 0
        bridge = None
        workspaces_path = None
        tmux = Tmux(socket=args.tmux_socket, names=profile.tmux)
        if args.pane == "left":
            if not args.center_pane:
                parser.error("--pane left needs --center-pane")
            bridge = TmuxBridge(tmux, args.state_file, args.center_pane, provider=provider, idle_cap=args.idle_cap,
                                profile=profile, layout_path=args.layout_file, interval=_pane_value(args, "interval"),
                                pane_idle_cap=_pane_value(args, "idle_cap"), provider_given=_given(args, "provider"))
            workspaces_path = args.workspaces_file
        elif args.pane in ("center", "right"):  # the Right pane builds the bridge too: it reclaims the centre and puts the viewer back
            bridge = TmuxBridge(tmux, args.state_file, args.center_pane or "", provider=provider, idle_cap=args.idle_cap,
                                profile=profile, layout_path=args.layout_file, interval=_pane_value(args, "interval"),
                                pane_idle_cap=_pane_value(args, "idle_cap"), provider_given=_given(args, "provider"))
        return _run(App(interval=args.interval, mode=args.pane, bridge=bridge, state_path=args.state_file,
                        layout_path=args.layout_file, workspaces_path=workspaces_path, provider=provider,
                        profile=profile, tmux=tmux, reclaim=args.pane == "right", idle_ttl=args.idle_ttl,
                        idle_cap=args.idle_cap, explicit=args.given))

    if args.once:
        cols, rows = _frame_size(args)
        state = build_snapshot(args.interval, workspaces_path=args.workspaces_file, provider=provider, profile=profile)
        sys.stdout.write(render_screen(state, cols, rows) + "\n")
        return 0

    in_workspace = bool(os.environ.get(profile.tmux.in_tmux_env))
    notice = ""
    if not args.standalone and not in_workspace and _stdin_is_tty():
        if tmux_available():
            if launch_tmux_workspace(args, profile=profile):
                return 0
            notice = "tmux workspace unavailable — standalone preview (check tmux for live 3-pane)"
        else:
            print(
                f"{profile.bin_name}: tmux is not installed; starting standalone preview "
                f"(install tmux for the 3-pane workspace)",
                file=sys.stderr,
            )
            notice = "tmux not found — standalone preview (install tmux for live 3-pane workspace)"
    return _run(App(interval=args.interval, layout_path=args.layout_file, workspaces_path=args.workspaces_file,
                    provider=provider, profile=profile, explicit=args.given,
                    **({"initial_notice": notice} if notice else {})))


def _returning_to_viewer(args: argparse.Namespace, profile: DeskProfile) -> Callable[[], object]:
    """After-exit step of a viewer desk's centre runner: hand the centre back to the viewer, if this pane still holds it."""
    tmux = Tmux(socket=args.tmux_socket, names=profile.tmux)
    pane = os.environ.get("TMUX_PANE", "")

    def back() -> None:
        try:
            return_to_viewer(tmux, pane)
        except (TmuxError, OSError):
            pass  # the runner's pane closes as it returns; the sidebar restores the viewer if the centre is still empty

    return back


def _detaching(args: argparse.Namespace, profile: DeskProfile) -> Callable[[], object]:
    """Ctrl+C at the centre runner's Enter prompt: detach the client that sent it, the runner keeps waiting."""
    tmux = Tmux(socket=args.tmux_socket, names=profile.tmux)
    pane = os.environ.get("TMUX_PANE", "")

    def detach() -> None:
        detach_pane_client(tmux, pane)

    return detach


def _set_default(parser: argparse.ArgumentParser, name: str, installed: Sequence[str], config_dir: Path) -> int:
    """``desk-cli --set-default NAME``: check NAME, save it to config.json, report it. Nothing else runs."""
    if len(installed) < 2:
        parser.error(f"--set-default: only {installed[0]} is installed, so desk-cli has no other provider to default to")
    if name not in installed:
        parser.error(f"--set-default {name}: its CLI is not installed (installed: {', '.join(installed)})")
    try:
        aside = write_default_provider(config_dir, name)
    except OSError as exc:
        print(f"{DESK_CLI_NAME}: could not save the default ({exc.strerror or exc})", file=sys.stderr)
        return 1
    if aside is not None:
        print(f"{DESK_CLI_NAME}: config.json was not a settings object; kept as {aside}")
    print(f"{DESK_CLI_NAME}: default provider set to {name} ({config_dir / CONFIG_FILE})")
    return 0


def _settings_screen(installed: Sequence[str], config_dir: Path, single: bool) -> int:
    """``--settings``: the settings screen on this terminal (the desk runs it in a tmux popup)."""
    if not _stdin_is_tty():
        print("--settings needs an interactive terminal", file=sys.stderr)
        return 1
    return run_settings(config_dir, installed, single)


def _focused_role(profile: DeskProfile, socket: str | None) -> str:
    """The focused pane's role for the F1 help; "" (every pane) when no desk is running on the server."""
    try:
        return focused_pane_role(Tmux(socket=socket, names=profile.tmux))
    except (TmuxError, OSError):
        return ""


def _stdin_is_tty() -> bool:
    return sys.stdin.isatty()


def _run(app: App) -> int:
    try:
        app.run()
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
