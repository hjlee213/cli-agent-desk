"""Tests for the tmux workspace: command construction (mocked tmux), bridge, centre runner and CLI routing."""

from __future__ import annotations

import shutil
import io
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import __main__ as cli  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.active_state import ActiveState, now_iso, read_active_state, write_active_state  # noqa: E402
from cli_agent_desk.providers.agy import AGY_TMUX  # noqa: E402
from cli_agent_desk.providers.claude import ClaudeProvider  # noqa: E402
from cli_agent_desk.providers.base import RUN_BUSY, RUN_IDLE, RUN_WAITING, LiveSession  # noqa: E402
from helpers import conv, skip_state_migration  # noqa: E402

NOW_TS = "5000"  # the patched clock; every @agy_last_used stamp the code writes is this value
WORKSPACE_OPTIONS = {"@agy_center": "%1", "@agy_left": "%0", "@agy_right": "%2", "@agy_win": "@0"}

setUpModule = skip_state_migration


class FakeTmux:
    """Records every argv and answers with plausible pane ids, session options and pane listings.

    ``pane_tables`` answers each ``list-panes -s`` call in turn (the last table repeats), so a
    test can show the state before and after a switch.
    """

    def __init__(
        self,
        returncode: int = 0,
        stderr: str = "",
        has_session: bool = False,
        pane_ids: list[str] | None = None,
        options: dict[str, str] | None = None,
        pane_tables: list[list[tuple[str, ...]]] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.returncode = returncode
        self.stderr = stderr
        self.session_alive = has_session
        self._pane_ids = iter(pane_ids or ["%0", "%1", "%2"])
        self.options = options or {}
        self.pane_tables = pane_tables or []
        self._listings = 0

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(argv)
        if argv[3:4] == ["has-session"]:
            return subprocess.CompletedProcess(argv, 0 if self.session_alive else 1, "", "")
        if argv[3:4] == ["kill-server"]:
            if self.returncode == 0:
                self.session_alive = False
            return subprocess.CompletedProcess(argv, self.returncode, "", self.stderr)
        if argv[3:4] == ["show-options"]:
            name = argv[-1]
            if name in self.options:
                return subprocess.CompletedProcess(argv, 0, self.options[name] + "\n", "")
            return subprocess.CompletedProcess(argv, 1, "", f"invalid option: {name}")
        if argv[3:4] == ["list-panes"] and "-s" in argv and self.pane_tables:
            table = self.pane_tables[min(self._listings, len(self.pane_tables) - 1)]
            self._listings += 1
            return subprocess.CompletedProcess(argv, 0, "".join("\t".join(row) + "\n" for row in table), "")
        stdout = ""
        if "-P" in argv:
            stdout = next(self._pane_ids) + "\n"
        return subprocess.CompletedProcess(argv, self.returncode, stdout, self.stderr)

    def subcommands(self) -> list[str]:
        return [argv[3] for argv in self.calls]

    def commands(self) -> list[list[str]]:
        return [argv[3:] for argv in self.calls]

    def find(self, name: str) -> list[list[str]]:
        return [argv for argv in self.calls if argv[3] == name]


def pane_row(pane_id: str, window: str, dead: str = "0", conv_id: str = "", last_used: str = "") -> tuple[str, ...]:
    return (pane_id, window, dead, conv_id, last_used)


def workspace_layout(centre_conv: str = "", centre_dead: str = "0", background: list | None = None) -> list:
    """Left %0, centre %1 and right %2 in the main window @0, plus any hidden conversation panes."""
    return [
        pane_row("%0", "@0"),
        pane_row("%1", "@0", centre_dead, centre_conv, "100"),
        pane_row("%2", "@0"),
        *(background or []),
    ]


class WidthTests(unittest.TestCase):
    def test_widths_add_up_to_the_terminal_with_separators(self) -> None:
        for cols in (70, 95, 120, 200):
            with self.subTest(cols=cols):
                left, centre, right = tl.layout_widths(cols)
                self.assertEqual(left + centre + right + 2, cols)
                self.assertGreaterEqual(left, tl.SIDE_MIN)
                self.assertGreaterEqual(right, tl.SIDE_MIN)

    def test_proportions_match_the_brief(self) -> None:
        self.assertEqual(tl.layout_widths(120), (31, 56, 31))
        self.assertEqual(tl.layout_widths(70), (24, 20, 24))

    def test_too_narrow_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            tl.layout_widths(tl.MIN_COLUMNS - 1)
        self.assertEqual(tl.layout_widths(tl.MIN_COLUMNS)[1], tl.CENTER_MIN)


class CommandBuilderTests(unittest.TestCase):
    def test_pane_commands_are_marked_and_point_at_the_bin_wrapper(self) -> None:
        command = tl.pane_shell_command(["--pane", "right"])
        words = shlex.split(command)
        self.assertEqual(words[0], "env")
        self.assertIn(f"{AGY_TMUX.in_tmux_env}=1", words)
        self.assertTrue(words[-3].endswith("desk-agy") or any(w.endswith("bin/desk-agy") for w in words))
        self.assertEqual(words[-2:], ["--pane", "right"])

    def test_pane_commands_name_the_socket_only_when_it_is_not_the_default(self) -> None:
        default = shlex.split(tl.pane_shell_command(tl.right_args(Path("/s/a.json"), 15), socket=tl.TMUX_SOCKET))
        self.assertEqual(default[-2:], ["--interval", "15"])
        self.assertNotIn("--tmux-socket", default)
        other = shlex.split(tl.pane_shell_command(tl.right_args(Path("/s/a.json"), 15), socket="other"))
        self.assertEqual(other[-4:], ["--interval", "15", "--tmux-socket", "other"])

    def test_sidebar_args_carry_the_centre_pane_id(self) -> None:
        args = tl.sidebar_args(Path("/s/active.json"), "%7", 15)
        self.assertEqual(args[:2], ["--pane", "left"])
        self.assertEqual(args[args.index("--center-pane") + 1], "%7")
        self.assertEqual(args[args.index("--state-file") + 1], "/s/active.json")

    def test_center_command_with_and_without_conversation(self) -> None:
        resumed = shlex.split(tl.center_command("abc", "/w/one"))
        self.assertIn("--center-runner", resumed)
        self.assertEqual(resumed[resumed.index("--conv") + 1], "abc")
        fresh = shlex.split(tl.center_command(None, "/w/one"))
        self.assertNotIn("--conv", fresh)
        self.assertEqual(fresh[fresh.index("--cwd") + 1], "/w/one")

    def test_right_args(self) -> None:
        args = tl.right_args(Path("/s/a.json"), 15)
        self.assertEqual(args, ["--pane", "right", "--state-file", "/s/a.json", "--interval", "15"])


class TmuxWrapperTests(unittest.TestCase):
    def test_every_call_uses_the_private_socket(self) -> None:
        fake = FakeTmux()
        tmux = tl.Tmux(runner=fake)
        tmux.run("list-sessions")
        self.assertEqual(fake.calls[0][:3], ["tmux", "-L", "cli-agent-desk-agy"])

    def test_failures_raise_with_tmux_stderr(self) -> None:
        tmux = tl.Tmux(runner=FakeTmux(returncode=1, stderr="no server running"))
        with self.assertRaises(tl.TmuxError) as ctx:
            tmux.run("split-window")
        self.assertIn("no server running", str(ctx.exception))

    def test_has_session_reports_existence_without_raising(self) -> None:
        self.assertFalse(tl.Tmux(runner=FakeTmux(has_session=False)).has_session())
        self.assertTrue(tl.Tmux(runner=FakeTmux(has_session=True)).has_session())

    def test_kill_server_and_kill_workspace_handle_running_and_stopped(self) -> None:
        running = FakeTmux(has_session=True)
        tmux = tl.Tmux(runner=running, socket="custom-sock")
        self.assertTrue(tl.kill_workspace(tmux))
        self.assertIn(["tmux", "-L", "custom-sock", "kill-server"], running.calls)
        self.assertFalse(running.session_alive)

        stopped = FakeTmux(returncode=1, stderr="no server running on /tmp/tmux-1000/cli-agent-desk-agy")
        self.assertFalse(tl.kill_workspace(tl.Tmux(runner=stopped)))

        missing = FakeTmux(returncode=1, stderr="error connecting to /tmp/tmux-1000/cli-agent-desk-agy (No such file or directory)")
        self.assertFalse(tl.Tmux(runner=missing).kill_server())

        broken = tl.Tmux(runner=FakeTmux(returncode=1, stderr="permission denied"))
        with self.assertRaises(tl.TmuxError) as ctx:
            broken.kill_server()
        self.assertIn("permission denied", str(ctx.exception))

    def test_attach_argv_and_env_allow_nesting(self) -> None:
        self.assertEqual(tl.attach_argv(), ["tmux", "-L", "cli-agent-desk-agy", "attach-session", "-t", "agy-desk"])
        env = tl.attach_env({"TMUX": "/tmp/outer,1,0", "HOME": "/h"})
        self.assertNotIn("TMUX", env)
        self.assertEqual(env["HOME"], "/h")


class CreateWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeTmux()
        self.tmux = tl.Tmux(runner=self.fake)
        self.state_path = Path("/tmp/agy-test-state.json")

    def test_session_is_created_with_size_and_options(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, "abc", "/w/one", self.state_path, 15)
        new = self.fake.find("new-session")[0]
        self.assertEqual(new[new.index("-x") + 1], "120")
        self.assertEqual(new[new.index("-y") + 1], "35")
        self.assertEqual(new[new.index("-s") + 1], "agy-desk")
        flat = [" ".join(argv[3:]) for argv in self.fake.calls]
        self.assertIn("set-option -t agy-desk mouse on", flat)
        self.assertIn("set-option -t agy-desk status off", flat)
        self.assertIn("set-option -s focus-events on", flat)
        self.assertIn("set-option -s escape-time 10", flat)

    def test_splits_use_the_brief_widths_and_targets(self) -> None:
        panes = tl.create_workspace(self.tmux, 120, 35, "abc", "/w/one", self.state_path, 15)
        splits = self.fake.find("split-window")
        self.assertEqual(len(splits), 2)
        first, second = splits
        self.assertEqual(first[first.index("-t") + 1], "%0")  # off the sidebar pane
        self.assertEqual(first[first.index("-l") + 1], str(120 - 31 - 1))  # everything right of the sidebar
        self.assertEqual(second[second.index("-t") + 1], "%1")  # the centre pane splits off the monitor
        self.assertEqual(second[second.index("-l") + 1], "31")
        self.assertEqual(panes, tl.WorkspacePanes(left="%0", center="%1", right="%2"))

    def test_centre_runs_agy_and_right_runs_the_monitor(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, "abc", "/w/one", self.state_path, 15)
        first, second = self.fake.find("split-window")
        self.assertIn("--center-runner", first[-1])
        self.assertIn("abc", first[-1])
        self.assertIn("--pane right", second[-1])

    def test_sidebar_is_respawned_with_the_centre_pane_id_and_centre_is_focused(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, None, "/w/one", self.state_path, 15)
        respawn = self.fake.find("respawn-pane")[0]
        self.assertEqual(respawn[respawn.index("-t") + 1], "%0")
        self.assertIn("-k", respawn)
        self.assertIn("--center-pane %1", respawn[-1])
        self.assertIn("--pane left", respawn[-1])
        select = self.fake.find("select-pane")[-1]
        self.assertEqual(select[select.index("-t") + 1], "%1")

    def test_nonexistent_start_directory_falls_back_to_home(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, "abc", "/definitely/missing", self.state_path, 15)
        first = self.fake.find("split-window")[0]
        self.assertEqual(first[first.index("-c") + 1], str(Path.home()))

    def test_centre_pane_is_stamped_with_its_conversation_and_last_used_time(self) -> None:
        with mock.patch.object(tl.time, "time", return_value=float(NOW_TS)):
            tl.create_workspace(self.tmux, 120, 35, "abc", "/w/one", self.state_path, 15)
        self.assertIn(["set-option", "-p", "-t", "%1", "@agy_conv", "abc"], self.fake.commands())
        self.assertIn(["set-option", "-p", "-t", "%1", "@agy_last_used", NOW_TS], self.fake.commands())

    def test_fresh_centre_is_stamped_with_an_empty_conversation(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, None, "/w/one", self.state_path, 15)
        self.assertIn(["set-option", "-p", "-t", "%1", "@agy_conv", ""], self.fake.commands())

    def test_the_session_records_the_three_panes_and_no_composer_options(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, "abc", "/w/one", self.state_path, 15)
        commands = self.fake.commands()
        self.assertIn(["set-option", "-t", tl.SESSION_NAME, "@agy_left", "%0"], commands)
        self.assertIn(["set-option", "-t", tl.SESSION_NAME, "@agy_right", "%2"], commands)
        self.assertFalse(any("composer" in part for c in commands for part in c))

    def test_hidden_windows_do_not_repeat_the_status_hint(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, "abc", "/w/one", self.state_path, 15)
        self.assertIn(["set-option", "-w", "-t", tl.SESSION_NAME, "window-status-format", ""], self.fake.commands())
        self.assertIn(["set-option", "-w", "-t", tl.SESSION_NAME, "window-status-current-format", tl.STATUS_HINT],
                      self.fake.commands())

    def test_tmux_failure_propagates(self) -> None:
        failing = tl.Tmux(runner=FakeTmux(returncode=1, stderr="boom"))
        with self.assertRaises(tl.TmuxError):
            tl.create_workspace(failing, 120, 35, None, "/w", self.state_path, 15)

    def test_copy_mode_preserves_selection_and_sets_clipboard_command(self) -> None:
        with mock.patch.object(tl, "detect_clipboard_command",
                               return_value="xclip -in -selection clipboard >/dev/null 2>&1"):
            tl.create_workspace(self.tmux, 120, 35, "abc", "/w/one", self.state_path, 15)
        commands = self.fake.commands()
        self.assertIn(["set-option", "-s", "set-clipboard", "on"], commands)
        self.assertIn(["set-option", "-s", "copy-command", "xclip -in -selection clipboard >/dev/null 2>&1"], commands)
        for event in ("DoubleClick1Pane", "TripleClick1Pane"):
            root_binds = [c for c in commands if c[:4] == ["bind-key", "-T", "root", event]]
            self.assertEqual(len(root_binds), 1)
            self.assertIn("copy-pipe-no-clear", root_binds[0][-1])
        for table in ("copy-mode", "copy-mode-vi"):
            self.assertTrue(any(c[:4] == ["bind-key", "-T", table, "MouseDragEnd1Pane"]
                                and "copy-pipe-no-clear" in " ".join(c) for c in commands))
            self.assertTrue(any(c[:4] == ["bind-key", "-T", table, "MouseDown1Pane"] for c in commands))
            self.assertTrue(any(c[:4] == ["bind-key", "-T", table, "DoubleClick1Pane"]
                                and "copy-pipe-no-clear" in " ".join(c) for c in commands))
            self.assertTrue(any(c[:4] == ["bind-key", "-T", table, "TripleClick1Pane"]
                                and "copy-pipe-no-clear" in " ".join(c) for c in commands))
            self.assertIn(["bind-key", "-T", table, "Enter", "send-keys", "-X", "copy-pipe-and-cancel"], commands)
            self.assertIn(["bind-key", "-T", table, "y", "send-keys", "-X", "copy-pipe-and-cancel"], commands)
            self.assertTrue(any(c[:4] == ["bind-key", "-T", table, "C-c"]
                                and "copy-pipe-and-cancel" in " ".join(c) for c in commands))

    def test_create_workspace_skips_copy_command_when_no_clipboard_tool_is_found(self) -> None:
        with mock.patch.object(tl, "detect_clipboard_command", return_value=None):
            tl.create_workspace(self.tmux, 120, 35, "abc", "/w/one", self.state_path, 15)
        commands = self.fake.commands()
        self.assertIn(["set-option", "-s", "set-clipboard", "on"], commands)
        self.assertFalse(any(c[:3] == ["set-option", "-s", "copy-command"] for c in commands))

    def test_create_workspace_ignores_unsupported_copy_command_option(self) -> None:
        fake = FakeTmux()

        def runner(argv: list[str]) -> subprocess.CompletedProcess:
            if argv[3:6] == ["set-option", "-s", "copy-command"]:
                fake.calls.append(argv)
                return subprocess.CompletedProcess(argv, 1, "", "invalid option: copy-command")
            return fake(argv)

        tmux = tl.Tmux(runner=runner)
        with mock.patch.object(tl, "detect_clipboard_command", return_value="pbcopy"):
            panes = tl.create_workspace(tmux, 120, 35, "abc", "/w/one", self.state_path, 15)
        self.assertEqual(panes, tl.WorkspacePanes(left="%0", center="%1", right="%2"))

    def test_touch_scroll_and_scrollbars_are_configured(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, "abc", "/w/one", self.state_path, 15)
        commands = self.fake.commands()
        self.assertIn(["set-option", "-t", tl.SESSION_NAME, "@agy_touch_scroll", "0"], commands)
        self.assertIn(["set-option", "-g", "pane-scrollbars", "auto-hide"], commands)
        self.assertIn(["set-option", "-g", "pane-scrollbars-position", "right"], commands)
        self.assertIn(["set-option", "-g", "pane-scrollbars-timeout", tl.SCROLLBAR_TIMEOUT_MS], commands)
        self.assertIn(["set-option", "-p", "-t", "%1", "pane-scrollbars-style", tl.CENTER_SCROLLBAR_STYLE], commands)
        self.assertTrue(any(c[:4] == ["bind-key", "-T", "root", "MouseDrag1ScrollbarSlider"]
                            and "scroll-to-mouse" in " ".join(c)
                            and "scroll-to-mouse -e" not in " ".join(c)
                            and "copy-mode -S -e" not in " ".join(c) for c in commands))
        self.assertTrue(any(c[:4] == ["bind-key", "-T", "root", "MouseDrag1Pane"]
                            and "@agy_touch_scroll" in " ".join(c)
                            and "copy-mode -S -e" not in " ".join(c) for c in commands))
        for key in ("C-MouseDrag1Pane", "C-MouseDrag1Empty"):
            self.assertIn(["unbind-key", "-n", key], commands)
        for key in tl.TOUCH_SCROLL_KEYS:
            self.assertTrue(any(c[:3] == ["bind-key", "-n", key]
                                and "@agy_touch_scroll" in " ".join(c) for c in commands))
        for table in ("copy-mode", "copy-mode-vi"):
            self.assertTrue(any(c[:4] == ["bind-key", "-T", table, "MouseDrag1Pane"]
                                and "scroll-to-mouse" in " ".join(c)
                                and "scroll-to-mouse -e" not in " ".join(c)
                                and "begin-selection" in " ".join(c) for c in commands))
            self.assertTrue(any(c[:4] == ["bind-key", "-T", table, "WheelUpPane"]
                                and f"-N {tl.WHEEL_SCROLL_LINES} scroll-up" in " ".join(c) for c in commands))
            self.assertTrue(any(c[:4] == ["bind-key", "-T", table, "WheelDownPane"]
                                and f"-N {tl.WHEEL_SCROLL_LINES} scroll-down" in " ".join(c) for c in commands))

    def test_create_workspace_ignores_unsupported_scrollbar_options(self) -> None:
        fake = FakeTmux()

        def runner(argv: list[str]) -> subprocess.CompletedProcess:
            cmd = argv[3:]
            if any("pane-scrollbars" in part for part in cmd):
                fake.calls.append(argv)
                return subprocess.CompletedProcess(argv, 1, "", "invalid option: pane-scrollbars")
            if cmd[:4] == ["bind-key", "-T", "root", "MouseDrag1ScrollbarSlider"]:
                fake.calls.append(argv)
                return subprocess.CompletedProcess(argv, 1, "", "unknown key: MouseDrag1ScrollbarSlider")
            return fake(argv)

        panes = tl.create_workspace(tl.Tmux(runner=runner), 120, 35, "abc", "/w/one", self.state_path, 15)
        self.assertEqual(panes, tl.WorkspacePanes(left="%0", center="%1", right="%2"))


class ClipboardDetectionTests(unittest.TestCase):
    @staticmethod
    def _which(*available: str):
        return lambda name: f"/usr/bin/{name}" if name in available else None

    def test_xclip_preferred_on_x11_with_stdio_redirect(self) -> None:
        cmd = tl.detect_clipboard_command(
            env={"DISPLAY": ":0"},
            which=self._which("xclip", "xsel"),
        )
        self.assertEqual(cmd, "xclip -in -selection clipboard >/dev/null 2>&1")

    def test_xsel_used_on_x11_when_xclip_missing(self) -> None:
        cmd = tl.detect_clipboard_command(env={"DISPLAY": ":0"}, which=self._which("xsel"))
        self.assertEqual(cmd, "xsel --clipboard --input")

    def test_wl_copy_used_on_wayland(self) -> None:
        cmd = tl.detect_clipboard_command(env={"WAYLAND_DISPLAY": "wayland-1"}, which=self._which("wl-copy"))
        self.assertEqual(cmd, "wl-copy")

    def test_pbcopy_used_when_no_display_server(self) -> None:
        cmd = tl.detect_clipboard_command(env={}, which=self._which("pbcopy"))
        self.assertEqual(cmd, "pbcopy")

    def test_termux_clipboard_fallback_skips_xclip_without_display(self) -> None:
        cmd = tl.detect_clipboard_command(env={}, which=self._which("xclip", "termux-clipboard-set"))
        self.assertEqual(cmd, "termux-clipboard-set")

    def test_termux_with_display_falls_back_when_xclip_fails(self):
        cmd = tl.detect_clipboard_command(env={"DISPLAY": ":0"}, which=self._which("xclip", "termux-clipboard-set"))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            for name, body in (("xclip", "exit 1"), ("termux-clipboard-set", f"cat >'{out}'")):
                stub = Path(tmp) / name
                stub.write_text(f"#!{shutil.which('sh')}\n{body}\n")
                stub.chmod(0o755)
            env = dict(os.environ, PATH=f"{tmp}{os.pathsep}{os.environ['PATH']}")
            subprocess.run(["sh", "-c", cmd], input="a\nb\n", text=True, env=env, check=True)
            self.assertEqual(out.read_text(), "a\nb\n")

    def test_returns_none_when_no_tool_available(self) -> None:
        self.assertIsNone(tl.detect_clipboard_command(env={"DISPLAY": ":0"}, which=self._which()))


class EnsureWorkspaceTests(unittest.TestCase):
    def test_existing_session_without_readable_desk_options_is_left_alone(self) -> None:
        fake = FakeTmux(has_session=True)  # display-message answers nothing: the desk options are unreadable
        with tempfile.TemporaryDirectory() as tmp:
            created = tl.ensure_workspace(tl.Tmux(runner=fake), 120, 35, 15, Path(tmp) / "a.json")
        self.assertFalse(created)
        self.assertEqual(fake.subcommands(), ["has-session", "display-message"])  # read, never changed

    def test_new_session_records_the_most_recent_conversation_first(self) -> None:
        fake = FakeTmux(has_session=False)
        convs = [conv("newest", "/w/one", "Newest"), conv("older", "/w/two")]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tl, "load_conversations", return_value=convs):
            path = Path(tmp) / "active.json"
            created = tl.ensure_workspace(tl.Tmux(runner=fake), 120, 35, 15, path)
            state = read_active_state(path)
        self.assertTrue(created)
        self.assertEqual(state.conversation_id, "newest")
        self.assertEqual(state.workspace_path, "/w/one")
        self.assertEqual(state.title, "Newest")
        self.assertEqual(state.known_ids, ("newest", "older"))
        self.assertTrue(state.launched_at)
        self.assertIn("new-session", fake.subcommands())

    def test_no_conversations_starts_a_fresh_session_in_home(self) -> None:
        fake = FakeTmux(has_session=False)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tl, "load_conversations", return_value=[]):
            path = Path(tmp) / "active.json"
            tl.ensure_workspace(tl.Tmux(runner=fake), 120, 35, 15, path)
            state = read_active_state(path)
        self.assertIsNone(state.conversation_id)
        self.assertEqual(state.title, tl.NEW_TITLE)
        self.assertEqual(state.workspace_path, str(Path.home()))

    def test_initial_pick_helper(self) -> None:
        self.assertEqual(tl.initial_pick([], "claude")[0], None)
        cid, workspace, title, provider = tl.initial_pick([conv("x", "/does/not/exist", "T")], "claude")
        self.assertEqual((cid, title, provider), ("x", "T", "claude"))
        self.assertEqual(workspace, "/does/not/exist")  # recorded as-is; the tmux cwd falls back to home


class BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = self._tmp.name
        self.path = Path(self._tmp.name) / "active.json"
        clock = mock.patch.object(tl.time, "time", return_value=float(NOW_TS))
        clock.start()
        self.addCleanup(clock.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def bridge(self, *pane_tables: list, pane_ids: list[str] | None = None) -> tuple[tl.TmuxBridge, FakeTmux]:
        fake = FakeTmux(pane_ids=pane_ids, options=dict(WORKSPACE_OPTIONS), pane_tables=list(pane_tables))
        return tl.TmuxBridge(tl.Tmux(runner=fake), self.path, "%1"), fake

    def test_first_switch_parks_a_new_window_and_swaps_it_into_the_centre(self) -> None:
        bridge, fake = self.bridge(workspace_layout(), pane_ids=["%7"])
        bridge.switch(conv("target", self.workspace, "Target chat"), "/ignored", ["target", "other"])
        state = read_active_state(self.path)
        self.assertEqual((state.conversation_id, state.title), ("target", "Target chat"))
        self.assertEqual(state.known_ids, ("target", "other"))

        new = fake.find("new-window")
        self.assertEqual(len(new), 1)
        self.assertIn("-d", new[0])
        self.assertEqual(new[0][new[0].index("-n") + 1], "conv-target")
        self.assertEqual(new[0][new[0].index("-c") + 1], self.workspace)
        self.assertIn("--conv target", new[0][-1])

        commands = fake.commands()
        stamp = commands.index(["set-option", "-p", "-t", "%7", "@agy_conv", "target"])
        self.assertIn(["set-option", "-p", "-t", "%7", "@agy_last_used", NOW_TS], commands)
        self.assertIn(["set-option", "-p", "-t", "%7", "pane-scrollbars-style", tl.CENTER_SCROLLBAR_STYLE], commands)
        swap = commands.index(["swap-pane", "-d", "-s", "%7", "-t", "%1"])
        self.assertLess(stamp, swap)
        self.assertIn(["set-option", "-t", tl.SESSION_NAME, "@agy_center", "%7"], commands)
        self.assertLess(swap, commands.index(["select-pane", "-t", "%7"]))
        self.assertIn(["set-option", "-p", "-t", "%1", "@agy_last_used", NOW_TS], commands)  # the pane being left
        self.assertEqual(bridge.center_pane, "%7")
        self.assertNotIn("kill-pane", fake.subcommands())

    def test_switching_back_to_a_running_conversation_reuses_its_pane(self) -> None:
        background = [pane_row("%7", "@5", conv_id="back", last_used="50")]
        bridge, fake = self.bridge(workspace_layout("now", background=background))
        bridge.switch(conv("back", self.workspace), "/ignored", ["back", "now"])
        self.assertEqual(fake.find("new-window"), [])
        self.assertIn(["swap-pane", "-d", "-s", "%7", "-t", "%1"], fake.commands())
        self.assertIn(["set-option", "-t", tl.SESSION_NAME, "@agy_center", "%7"], fake.commands())
        self.assertIn(["set-option", "-p", "-t", "%7", "@agy_last_used", NOW_TS], fake.commands())
        self.assertEqual(bridge.center_pane, "%7")

    def test_switching_to_the_running_centre_only_refreshes_it(self) -> None:
        bridge, fake = self.bridge(workspace_layout("same"))
        bridge.switch(conv("same", self.workspace), "/ignored", ["same"])
        self.assertEqual(fake.find("new-window"), [])
        self.assertNotIn("swap-pane", fake.subcommands())
        self.assertIn(["set-option", "-p", "-t", "%1", "@agy_last_used", NOW_TS], fake.commands())
        self.assertEqual(fake.commands()[-1], ["select-pane", "-t", "%1"])

    def test_fresh_session_is_stamped_with_its_resolved_id_before_it_is_swapped_away(self) -> None:
        write_active_state(
            ActiveState(conversation_id="resolved-1", workspace_path=self.workspace, title="New",
                        launched_at=now_iso(), known_ids=()),
            self.path,
        )
        bridge, fake = self.bridge(workspace_layout(""), pane_ids=["%7"])
        bridge.switch(conv("other", self.workspace), "/ignored", ["other"])
        commands = fake.commands()
        stamp = commands.index(["set-option", "-p", "-t", "%1", "@agy_conv", "resolved-1"])
        self.assertLess(stamp, commands.index(["swap-pane", "-d", "-s", "%7", "-t", "%1"]))

    def test_a_centre_that_already_has_its_conversation_is_not_restamped(self) -> None:
        write_active_state(
            ActiveState(conversation_id="resolved-1", workspace_path=self.workspace, title="New",
                        launched_at=now_iso(), known_ids=()),
            self.path,
        )
        bridge, fake = self.bridge(workspace_layout("kept"), pane_ids=["%7"])
        bridge.switch(conv("other", self.workspace), "/ignored", ["other"])
        conv_writes = [c for c in fake.commands() if c[:5] == ["set-option", "-p", "-t", "%1", "@agy_conv"]]
        self.assertEqual(conv_writes, [])

    def test_dead_centre_is_killed_after_the_swap(self) -> None:
        bridge, fake = self.bridge(workspace_layout("gone", centre_dead="1"), pane_ids=["%7"])
        bridge.switch(conv("next", self.workspace), "/ignored", [])
        commands = fake.commands()
        swap = commands.index(["swap-pane", "-d", "-s", "%7", "-t", "%1"])
        self.assertLess(swap, commands.index(["kill-pane", "-t", "%1"]))
        self.assertNotIn(["set-option", "-p", "-t", "%1", "@agy_last_used", NOW_TS], commands)
        self.assertEqual(bridge.center_pane, "%7")

    def _eviction_case(self, live: dict[str, LiveSession] | None = None) -> list[list[str]]:
        """Switch from a centre with eight parked conversations to a new one; returns the kill-pane commands.

        ``live`` is what the provider reports for them. Conversations it does not name have no live marker.
        """
        background = [pane_row(f"%{10 + i}", "@5", conv_id=f"c{i}", last_used=str(1000 + i)) for i in range(8)]
        before = workspace_layout("cur", background=background)
        after = [
            pane_row("%0", "@0"),
            pane_row("%7", "@0", conv_id="next", last_used=NOW_TS),
            pane_row("%2", "@0"),
            pane_row("%1", "@5", conv_id="cur", last_used=NOW_TS),
            *background,
        ]
        bridge, fake = self.bridge(before, after, pane_ids=["%7"])
        with mock.patch.object(bridge.provider, "live_states", return_value=live or {}):
            bridge.switch(conv("next", self.workspace), "/ignored", [])
        return [c for c in fake.commands() if c[0] == "kill-pane"]

    def test_parked_conversations_past_the_idle_cap_are_reclaimed_longest_idle_first(self) -> None:
        # Eight parked, all idle without status times: the cap of four keeps the four most recently hidden.
        self.assertEqual(self._eviction_case(), [["kill-pane", "-t", f"%{pane}"] for pane in (10, 11, 12, 13)])

    def test_busy_and_waiting_parked_conversations_are_kept_and_not_counted(self) -> None:
        live = {"c0": LiveSession(RUN_BUSY), "c1": LiveSession(RUN_WAITING, waiting_for="input needed")}
        # Six idle remain, so two go; the busy and waiting ones are never candidates.
        self.assertEqual(self._eviction_case(live), [["kill-pane", "-t", "%12"], ["kill-pane", "-t", "%13"]])

    def test_a_long_idle_conversation_hidden_last_is_not_the_first_to_go(self) -> None:
        live = {"c7": LiveSession(RUN_IDLE, status_since=100.0)}  # idle the longest, but hidden last
        self.assertEqual(self._eviction_case(live), [["kill-pane", "-t", f"%{pane}"] for pane in (10, 11, 12, 13)])

    def test_a_parked_process_with_children_is_kept_and_not_counted(self) -> None:
        live = {"c7": LiveSession(RUN_IDLE, status_since=100.0, pid=4242)}
        with mock.patch.object(tl, "process_children", return_value={4242: [9001]}):
            kills = self._eviction_case(live)
        # c7 has a background child, so the seven others remain and three of them go.
        self.assertEqual(kills, [["kill-pane", "-t", pane] for pane in ("%10", "%11", "%12")])

    def test_a_new_session_switch_never_reuses_a_pane_and_clears_the_conversation_id(self) -> None:
        background = [pane_row("%7", "@5", conv_id="", last_used="5")]
        bridge, fake = self.bridge(workspace_layout("a", background=background), pane_ids=["%8"])
        bridge.switch(None, self.workspace, ["a"])
        state = read_active_state(self.path)
        self.assertIsNone(state.conversation_id)
        self.assertEqual(state.title, tl.NEW_TITLE)
        new = fake.find("new-window")
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0][new[0].index("-n") + 1], "conv-new")
        self.assertNotIn("--conv", new[0][-1])
        self.assertIn("--center-runner", new[0][-1])
        self.assertIn(["set-option", "-p", "-t", "%8", "@agy_conv", ""], fake.commands())

    def test_a_new_parked_pane_is_stamped_after_it_is_tied_to_a_conversation(self) -> None:
        # The right pane sweeps parked conversations on its own clock. reclaim_hidden skips a pane with no stamp, so the
        # stamp (which marks the pane as set up) is written last, once its conversation is in place.
        bridge, fake = self.bridge(workspace_layout(), pane_ids=["%7"])
        bridge.switch(conv("next", self.workspace), "/x", [])
        commands = fake.commands()
        stamp = next(i for i, c in enumerate(commands) if c[:5] == ["set-option", "-p", "-t", "%7", "@agy_last_used"])
        tie = next(i for i, c in enumerate(commands) if c[:5] == ["set-option", "-p", "-t", "%7", "@agy_conv"])
        self.assertGreater(stamp, tie)

    def test_missing_directory_is_replaced_by_home_for_the_new_window(self) -> None:
        bridge, fake = self.bridge(workspace_layout(), pane_ids=["%7"])
        bridge.switch(conv("gone", "/no/such/dir"), "/x", [])
        new = fake.find("new-window")[0]
        self.assertEqual(new[new.index("-c") + 1], str(Path.home()))


class CenterRunnerTests(unittest.TestCase):
    def test_resumes_the_conversation_and_waits_for_enter_before_restarting(self) -> None:
        calls: list[tuple] = []
        answers = iter(["\n", ""])  # Enter restarts once, then EOF ends the runner

        def runner(argv, cwd, env, check):
            calls.append((argv, cwd, env.get("TERMUX_VERSION")))

        out = io.StringIO()
        with redirect_stdout(out), \
                mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch("cli_agent_desk.data.is_termux", return_value=True):
            code = tl.run_center_runner("abc", "/", runner=runner, read_line=lambda: next(answers))
        self.assertEqual(code, 0)
        self.assertEqual([c[0] for c in calls], [["agy", "-r", "abc"], ["agy", "-r", "abc"]])
        self.assertEqual(calls[0][2], "1")
        self.assertEqual(out.getvalue().count("[agy exited - select a conversation on the left or press Enter to restart]"), 2)

    def test_ctrl_c_at_the_enter_prompt_detaches_and_keeps_waiting(self) -> None:
        calls: list[str] = []
        answers = iter([KeyboardInterrupt(), "\n", ""])  # Ctrl+C at the prompt, then Enter restarts, then EOF ends it

        def read_line() -> str:
            answer = next(answers)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        def runner(argv, cwd, env, check):
            calls.append("run")

        out = io.StringIO()
        with redirect_stdout(out), \
                mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch("cli_agent_desk.data.is_termux", return_value=False):
            code = tl.run_center_runner("abc", "/", runner=runner, read_line=read_line,
                                        detach=lambda: calls.append("detach"))
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["run", "detach", "run"])
        self.assertEqual(out.getvalue().count("press Enter"), 2)  # one prompt per CLI exit: Ctrl+C does not repeat it

    def test_center_runner_omits_termux_version_outside_termux(self) -> None:
        envs: list[dict[str, str]] = []
        with redirect_stdout(io.StringIO()), \
                mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch("cli_agent_desk.data.is_termux", return_value=False):
            tl.run_center_runner("abc", "/", runner=lambda argv, env, **kw: envs.append(env), read_line=lambda: "")
        self.assertNotIn("TERMUX_VERSION", envs[0])

    def test_new_session_runs_plain_agy(self) -> None:
        calls: list[list[str]] = []
        with redirect_stdout(io.StringIO()):
            tl.run_center_runner(None, "/", runner=lambda argv, **kw: calls.append(argv), read_line=lambda: "")
        self.assertEqual(calls, [["agy"]])

    def test_missing_agy_is_reported_and_the_pane_stays_usable(self) -> None:
        def runner(argv, **kw):
            raise FileNotFoundError("agy")

        out = io.StringIO()
        with redirect_stdout(out):
            code = tl.run_center_runner(None, "/", runner=runner, read_line=lambda: "")
        self.assertEqual(code, 0)
        self.assertIn("agy not found in PATH", out.getvalue())

    def test_ctrl_c_inside_agy_returns_to_the_message(self) -> None:
        def runner(argv, **kw):
            raise KeyboardInterrupt

        out = io.StringIO()
        with redirect_stdout(out):
            tl.run_center_runner("abc", "/", runner=runner, read_line=lambda: "")
        self.assertIn("[agy exited", out.getvalue())


class DetachPaneClientTests(unittest.TestCase):
    def test_only_the_client_showing_the_pane_is_detached(self) -> None:
        calls: list[list[str]] = []

        def runner(argv):
            calls.append(argv[3:])  # argv is tmux -L <socket> <command ...>
            if argv[3] == "list-clients":
                return subprocess.CompletedProcess(argv, 0, stdout="/dev/pts/1 %1\n/dev/pts/2 %2\n", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        tl.detach_pane_client(tl.Tmux(runner=runner, socket="s"), "%2")
        self.assertEqual(calls, [["list-clients", "-F", "#{client_name} #{pane_id}"],
                                 ["detach-client", "-t", "/dev/pts/2"]])

    def test_no_pane_id_or_no_client_detaches_nothing_and_a_tmux_error_is_ignored(self) -> None:
        calls: list[list[str]] = []

        def runner(argv):
            calls.append(argv[3:])
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no clients")

        tl.detach_pane_client(tl.Tmux(runner=runner, socket="s"), "")
        self.assertEqual(calls, [])
        tl.detach_pane_client(tl.Tmux(runner=runner, socket="s"), "%2")  # the listing fails: nothing raises
        self.assertEqual(calls, [["list-clients", "-F", "#{client_name} #{pane_id}"]])


class CliRoutingTests(unittest.TestCase):
    def test_pane_left_requires_a_centre_pane(self) -> None:
        with self.assertRaises(SystemExit) as ctx, redirect_stdout(io.StringIO()):
            cli.main(["--pane", "left"])
        self.assertEqual(ctx.exception.code, 2)

    def test_center_runner_arguments_reach_the_runner(self) -> None:
        with mock.patch.object(cli, "run_center_runner", return_value=0) as runner:
            code = cli.main(["--center-runner", "--conv", "abc", "--cwd", "/w/one"])
        runner.assert_called_once_with("abc", "/w/one", provider=mock.ANY, detach=mock.ANY)
        self.assertEqual(runner.call_args.kwargs["provider"].name, "agy")
        self.assertEqual(code, 0)

    def test_restart_keeps_the_agent_panes_and_stops_only_the_desk_panes(self) -> None:
        order: list[str] = []
        out = io.StringIO()
        with mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True), \
                mock.patch.object(tl.Tmux, "has_session", return_value=True), \
                mock.patch.object(cli, "running_agent_panes", return_value=[object(), object()]), \
                mock.patch.object(cli, "running_tool_panes", return_value=[]), \
                mock.patch.object(cli, "stop_desk_panes", side_effect=lambda tmux: order.append("stop")), \
                mock.patch.object(cli, "kill_workspace", side_effect=lambda tmux: order.append("kill")), \
                mock.patch.object(cli, "launch_tmux_workspace", side_effect=lambda args, profile=None: order.append("launch") or True), \
                mock.patch.dict(os.environ, {}, clear=False), redirect_stdout(out):
            os.environ.pop(AGY_TMUX.in_tmux_env, None)
            code = cli.main(["--restart", "--tmux-socket", "my-sock"])
        self.assertEqual(code, 0)
        self.assertEqual(order, ["stop", "launch"])  # the server is not killed while agents run
        self.assertIn("kept 2 running agent pane(s)", out.getvalue())

    def test_restart_stops_with_a_message_when_the_desk_cannot_be_read(self) -> None:
        err = io.StringIO()
        with mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True), \
                mock.patch.object(tl.Tmux, "has_session", return_value=True), \
                mock.patch.object(cli, "running_agent_panes", return_value=[object()]), \
                mock.patch.object(cli, "running_tool_panes", return_value=[]), \
                mock.patch.object(cli, "stop_desk_panes", side_effect=tl.TmuxError("workspace option @x_left is not set")), \
                mock.patch.object(cli, "kill_workspace") as kill_fn, \
                mock.patch.object(cli.sys, "stderr", err), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(AGY_TMUX.in_tmux_env, None)
            code = cli.main(["--restart", "--tmux-socket", "my-sock"])
        self.assertEqual(code, 1)
        kill_fn.assert_not_called()
        self.assertIn("not set", err.getvalue())

    def test_default_launch_goes_to_tmux_when_available(self) -> None:
        with mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "launch_tmux_workspace", return_value=True) as launch, \
                mock.patch.object(cli, "App") as app, \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(AGY_TMUX.in_tmux_env, None)
            self.assertEqual(cli.main([]), 0)
        launch.assert_called_once()
        app.assert_not_called()

    def test_standalone_flag_never_touches_tmux(self) -> None:
        with mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "launch_tmux_workspace") as launch, \
                mock.patch.object(cli, "App") as app:
            cli.main(["--standalone"])
        launch.assert_not_called()
        app.assert_called_once()

    def test_inside_a_workspace_pane_the_default_is_standalone(self) -> None:
        with mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "launch_tmux_workspace") as launch, \
                mock.patch.object(cli, "App") as app, \
                mock.patch.dict(os.environ, {AGY_TMUX.in_tmux_env: "1"}):
            cli.main([])
        launch.assert_not_called()
        app.assert_called_once()

    def test_no_tmux_binary_falls_back_to_standalone(self) -> None:
        with mock.patch.object(cli, "tmux_available", return_value=False), \
                mock.patch.object(cli, "launch_tmux_workspace") as launch, \
                mock.patch.object(cli, "App") as app, \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True):
            os.environ.pop(AGY_TMUX.in_tmux_env, None)
            cli.main([])
        launch.assert_not_called()
        app.assert_called_once()

    def test_launch_replaces_the_process_with_tmux_attach(self) -> None:
        execs: list[tuple] = []
        args = cli.build_parser().parse_args(["--interval", "15", "--state-file", "/s/a.json"])
        fake = FakeTmux(has_session=True)
        ok = cli.launch_tmux_workspace(args, tmux=tl.Tmux(runner=fake),
                                       exec_fn=lambda prog, argv, env: execs.append((prog, argv, env)))
        self.assertTrue(ok)
        self.assertEqual(execs[0][1], tl.attach_argv())
        self.assertNotIn("TMUX", execs[0][2])

    def test_broken_tmux_falls_back_with_a_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = cli.build_parser().parse_args(["--state-file", str(Path(tmp) / "a.json")])
            failing = tl.Tmux(runner=FakeTmux(returncode=1, stderr="no tmux"))
            err = io.StringIO()
            with mock.patch.object(cli.sys, "stderr", err), mock.patch.object(tl, "load_conversations", return_value=[]):
                ok = cli.launch_tmux_workspace(args, tmux=failing, exec_fn=lambda *a: self.fail("must not exec"))
        self.assertFalse(ok)
        self.assertIn("starting standalone", err.getvalue())

    def test_pane_once_renders_without_a_terminal(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out), tempfile.TemporaryDirectory() as tmp:
            code = cli.main(["--pane", "right", "--once", "--cols", "28", "--rows", "24", "--layout", "columns",
                             "--state-file", str(Path(tmp) / "none.json")])
        self.assertEqual(code, 0)
        self.assertIn("Waiting for a new", out.getvalue())

    def test_kill_stops_running_workspace_and_reports_when_already_stopped(self) -> None:
        out = io.StringIO()
        with mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "kill_workspace", return_value=True) as kill_fn, \
                redirect_stdout(out):
            code = cli.main(["--kill", "--tmux-socket", "my-sock"])
        self.assertEqual(code, 0)
        self.assertEqual(kill_fn.call_args[0][0].socket, "my-sock")
        self.assertIn("workspace stopped", out.getvalue())

        out = io.StringIO()
        with mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "kill_workspace", return_value=False), \
                redirect_stdout(out):
            code = cli.main(["--kill"])
        self.assertEqual(code, 0)
        self.assertIn("no running workspace", out.getvalue())

    def test_kill_requires_tmux_and_surfaces_tmux_error(self) -> None:
        err = io.StringIO()
        with mock.patch.object(cli, "tmux_available", return_value=False), \
                mock.patch.object(cli.sys, "stderr", err):
            self.assertEqual(cli.main(["--kill"]), 1)
        self.assertIn("tmux is not installed", err.getvalue())

        err = io.StringIO()
        with mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "kill_workspace", side_effect=tl.TmuxError("boom")), \
                mock.patch.object(cli.sys, "stderr", err):
            self.assertEqual(cli.main(["--kill"]), 1)
        self.assertIn("boom", err.getvalue())

    def test_restart_kills_then_launches_workspace(self) -> None:
        order: list[str] = []

        def fake_kill(tmux):
            order.append(f"kill:{tmux.socket}")
            return True

        def fake_launch(args, profile=None):
            order.append(f"launch:{args.tmux_socket}")
            return True

        with mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True), \
                mock.patch.object(cli, "kill_workspace", side_effect=fake_kill), \
                mock.patch.object(cli, "launch_tmux_workspace", side_effect=fake_launch), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(AGY_TMUX.in_tmux_env, None)
            code = cli.main(["--restart", "--tmux-socket", "my-sock"])
        self.assertEqual(code, 0)
        self.assertEqual(order, ["kill:my-sock", "launch:my-sock"])

    def test_restart_refuses_inside_workspace_or_without_tmux(self) -> None:
        err = io.StringIO()
        with mock.patch.object(cli, "kill_workspace") as kill_fn, \
                mock.patch.object(cli.sys, "stderr", err), \
                mock.patch.dict(os.environ, {AGY_TMUX.in_tmux_env: "1"}):
            code = cli.main(["--restart"])
        self.assertEqual(code, 1)
        kill_fn.assert_not_called()
        self.assertIn("--restart", err.getvalue())

        err = io.StringIO()
        with mock.patch.object(cli, "tmux_available", return_value=False), \
                mock.patch.object(cli.sys, "stderr", err), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(AGY_TMUX.in_tmux_env, None)
            self.assertEqual(cli.main(["--restart"]), 1)
        self.assertIn("requires tmux", err.getvalue())

    def test_kill_and_restart_are_mutually_exclusive(self) -> None:
        with self.assertRaises(SystemExit) as ctx, mock.patch.object(cli.sys, "stderr", io.StringIO()):
            cli.main(["--kill", "--restart"])
        self.assertEqual(ctx.exception.code, 2)


class RawRunTests(unittest.TestCase):
    def test_raw_keeps_empty_edge_fields_and_only_drops_the_final_newline(self) -> None:
        tmux = tl.Tmux(runner=lambda argv: subprocess.CompletedProcess(argv, 0, "\tb\t\n", ""))
        self.assertEqual(tmux.run("display-message", raw=True), "\tb\t")
        self.assertEqual(tmux.run("display-message"), "b")


class PaneLayoutFileArgTests(unittest.TestCase):
    def test_layout_file_is_added_only_when_given(self) -> None:
        with_layout = tl.sidebar_args(Path("/s/active.json"), "%7", 15, Path("/s/layout.json"))
        self.assertEqual(with_layout[-2:], ["--layout-file", "/s/layout.json"])
        self.assertNotIn("--layout-file", tl.sidebar_args(Path("/s/active.json"), "%7", 15))
        self.assertEqual(tl.right_args(Path("/s/a.json"), 15, Path("/s/l.json"))[-2:], ["--layout-file", "/s/l.json"])

    def test_create_workspace_hands_the_layout_file_to_both_side_panes(self) -> None:
        fake = FakeTmux()
        tl.create_workspace(tl.Tmux(runner=fake), 120, 35, None, "/w/one", Path("/s/a.json"), 15, Path("/s/l.json"))
        right_split = fake.find("split-window")[1]
        respawn = fake.find("respawn-pane")[0]
        self.assertIn("--layout-file /s/l.json", right_split[-1])
        self.assertIn("--layout-file /s/l.json", respawn[-1])

    def test_create_workspace_without_a_layout_file_passes_none_through(self) -> None:
        fake = FakeTmux()
        tl.create_workspace(tl.Tmux(runner=fake), 120, 35, None, "/w/one", Path("/s/a.json"), 15)
        for argv in fake.find("split-window") + fake.find("respawn-pane"):
            self.assertNotIn("--layout-file", argv[-1])


class FailingTmux(FakeTmux):
    """FakeTmux where the listed tmux subcommands exit non-zero."""

    def __init__(self, fail_on: tuple[str, ...]) -> None:
        super().__init__()
        self.fail_on = fail_on

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        if argv[3] in self.fail_on:
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", f"{argv[3]} boom")
        return super().__call__(argv)


class CreateWorkspaceCleanupTests(unittest.TestCase):
    def test_a_failure_after_new_session_removes_the_half_built_session(self) -> None:
        fake = FailingTmux(("respawn-pane",))
        with self.assertRaises(tl.TmuxError) as ctx:
            tl.create_workspace(tl.Tmux(runner=fake), 120, 35, None, "/w/one", Path("/s/a.json"), 15)
        self.assertIn("respawn-pane", str(ctx.exception))
        self.assertEqual(fake.commands()[-1], ["kill-session", "-t", tl.SESSION_NAME])

    def test_a_failing_cleanup_does_not_hide_the_original_error(self) -> None:
        fake = FailingTmux(("split-window", "kill-session"))
        with self.assertRaises(tl.TmuxError) as ctx:
            tl.create_workspace(tl.Tmux(runner=fake), 120, 35, None, "/w/one", Path("/s/a.json"), 15)
        self.assertIn("split-window", str(ctx.exception))


class GtkHostCliTests(unittest.TestCase):
    def test_gtk_flag_refuses_to_run_inside_workspace(self) -> None:
        err = io.StringIO()
        with mock.patch.dict(os.environ, {AGY_TMUX.in_tmux_env: "1"}), mock.patch.object(sys, "stderr", err):
            code = cli.main(["--gtk"])
        self.assertEqual(code, 1)
        self.assertIn("--gtk", err.getvalue())

    def test_gtk_flag_forwards_options_and_returns_host_exit_code(self) -> None:
        from cli_agent_desk import gtk_host as gh

        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(gh, "launch_gtk_host", return_value=0) as launch,
        ):
            code = cli.main(["--gtk", "--title", "My TUI", "--font", "D2Coding 13", "--bg", "#ffffff", "--fg", "#000000"])
        self.assertEqual(code, 0)
        launch.assert_called_once_with(
            app_args=[],
            title="My TUI",
            font="D2Coding 13",
            bg="#ffffff",
            fg="#000000",
            icon=None,
            wm_class=None,
            provider=mock.ANY,
        )
        self.assertEqual(launch.call_args.kwargs["provider"].primary.name, "agy")  # the host gets the desk's profile

    def test_gtk_flag_reports_runtime_error_cleanly(self) -> None:
        from cli_agent_desk import gtk_host as gh

        err = io.StringIO()
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(gh, "launch_gtk_host", side_effect=RuntimeError("no display")),
            mock.patch.object(sys, "stderr", err),
        ):
            code = cli.main(["--gtk"])
        self.assertEqual(code, 1)
        self.assertIn("no display", err.getvalue())


class CollapsedPaneBridgeTests(unittest.TestCase):
    """A side pane collapsed into a hidden window is kept by the bridge: never swapped in, never evicted."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = self._tmp.name
        self.path = Path(self._tmp.name) / "active.json"
        clock = mock.patch.object(tl.time, "time", return_value=float(NOW_TS))
        clock.start()
        self.addCleanup(clock.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_switching_keeps_a_hidden_side_pane_out_of_the_swap_and_the_eviction(self) -> None:
        # The collapsed left pane sits in a background window with no conversation, so it has the
        # oldest (empty) last-used stamp. Without the keep-list it would be the first pane evicted.
        left_hidden = pane_row("%0", "@5")
        background = [pane_row(f"%{10 + i}", "@5", conv_id=f"c{i}", last_used=str(1000 + i)) for i in range(8)]
        before = [left_hidden, pane_row("%1", "@0", conv_id="cur", last_used="100"),
                  pane_row("%2", "@0"), *background]
        after = [pane_row("%7", "@0", conv_id="next", last_used=NOW_TS), pane_row("%2", "@0"),
                 pane_row("%1", "@5", conv_id="cur", last_used=NOW_TS), left_hidden, *background]
        fake = FakeTmux(pane_ids=["%7"], options=dict(WORKSPACE_OPTIONS), pane_tables=[before, after])
        bridge = tl.TmuxBridge(tl.Tmux(runner=fake), self.path, "%1")
        with mock.patch.object(bridge.provider, "live_states", return_value={}):
            bridge.switch(conv("next", self.workspace), "/ignored", [])
        kills = [c for c in fake.commands() if c[0] == "kill-pane"]
        self.assertEqual(kills, [["kill-pane", "-t", f"%{pane}"] for pane in (10, 11, 12, 13)])
        self.assertNotIn(["kill-pane", "-t", "%0"], kills)
        self.assertNotIn(["swap-pane", "-d", "-s", "%0", "-t", "%1"], fake.commands())


class CenterArgvTests(unittest.TestCase):
    """A centre run resumes a Claude conversation by its transcript file, not by the provider's recent list."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def provider(self) -> ClaudeProvider:
        return ClaudeProvider(claude_dir=self.root, state_dir=self.root / "state", quota_path=self.root / "quota.json")

    def test_an_old_conversation_outside_the_recent_list_resumes(self) -> None:
        conv = str(uuid.uuid4())
        transcript = self.root / "projects" / "-work" / f"{conv}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n", encoding="utf-8")
        provider = self.provider()
        with mock.patch.object(provider, "list_conversations", return_value=[]):  # the newest 200 do not include it
            self.assertEqual(tl._center_argv(provider, conv), provider.resume_argv(conv))

    def test_a_conversation_without_a_transcript_starts_under_its_id(self) -> None:
        conv = str(uuid.uuid4())
        provider = self.provider()
        with mock.patch.object(provider, "list_conversations", return_value=[]):
            self.assertEqual(tl._center_argv(provider, conv), provider.new_argv(conv))

    def test_no_conversation_starts_a_new_session(self) -> None:
        self.assertEqual(tl._center_argv(self.provider(), None), self.provider().new_argv(None))


if __name__ == "__main__":
    unittest.main()
