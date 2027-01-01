"""Shell panel: a shell in the conversation's folder beside the centre; in the columns layout it takes the context pane's place.

Unit checks: the width rules, the shell command, the command lines, the button placement and the [>_] x label, the entry
point's arguments. Real-tmux checks on a private socket: show and hide, the shared width with the context pane (the round
trip keeps the left and centre widths), the window widths, F3 and zen, the shell's own exit, restart, kill, the exit hook,
the job rule, the bottom layout, and the side-pane buttons and real side-pane apps. Real key presses and SGR clicks go
through an outer client attached to the desk, as a terminal would send them.
"""

from __future__ import annotations

import io
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import __main__ as entry  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk import ui  # noqa: E402
from cli_agent_desk.active_state import ActiveState, now_iso, write_active_state  # noqa: E402
from cli_agent_desk.desk import DESK_CLI_TMUX, LAYOUT_BOTTOM, LAYOUT_COLUMNS, desk_cli_profile  # noqa: E402
from cli_agent_desk.layout_store import SavedLayout, read_layout  # noqa: E402

REAL_PANE_COMMAND = tl.pane_shell_command  # the fixture stubs it; the real side-pane apps need the real one
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
ANSI = re.compile(r"\x1b\[[0-9;]*m")
SHELL_STUB = "exec sleep 300"
CROSS = "\u00d7"


def wait_until(predicate, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return predicate()


def first_row(pane: str, state: ui.ViewState, width: int, height: int = 30) -> str:
    """The first text row of a pane as drawn, without colours."""
    return ANSI.sub("", ui.render_pane(pane, state, width, height).split("\n")[0]).rstrip()


class ToolPanelWidthTests(unittest.TestCase):
    def test_the_bottom_layout_panel_keeps_a_hundred_columns_for_the_centre_when_it_can(self) -> None:
        self.assertEqual(tl.tool_panel_width(200), 100)
        self.assertEqual(tl.tool_panel_width(150), 50)

    def test_the_panel_is_at_least_fifty_or_half_the_room(self) -> None:
        self.assertEqual(tl.tool_panel_width(120), 50)
        self.assertEqual(tl.tool_panel_width(80), 40)
        self.assertEqual(tl.tool_panel_width(30), 15)

    def test_the_panel_is_at_most_a_hundred_and_at_least_one_column(self) -> None:
        self.assertEqual(tl.tool_panel_width(1000), 100)
        self.assertEqual(tl.tool_panel_width(1), 1)

    def test_the_columns_shell_takes_the_context_width_fitted_beside_the_left_pane(self) -> None:
        self.assertEqual(tl._shell_width(300, 78, 78), 78)
        self.assertEqual(tl._shell_width(300, 78, 120), 120)
        self.assertEqual(tl._shell_width(300, None, 120), 120)
        narrow = tl._shell_width(150, 78, 120)  # a narrow window: the shell gives up columns, the centre keeps CENTER_MIN
        self.assertLess(narrow, 120)
        self.assertTrue(150 - 78 - narrow - 2 >= tl.CENTER_MIN)


class BottomSavedWidthTests(unittest.TestCase):
    def test_a_saved_width_replaces_the_rule_but_the_centre_keeps_its_minimum(self) -> None:
        self.assertEqual(tl.tool_panel_width(220, 130), 130)
        self.assertEqual(tl.tool_panel_width(220, 300), 220 - tl.CENTER_MIN)
        self.assertEqual(tl.tool_panel_width(60, 90), 60 - tl.CENTER_MIN)
        self.assertEqual(tl.tool_panel_width(220), 100)

    def test_the_saved_width_is_not_cut_to_the_rule_maximum(self) -> None:
        self.assertEqual(tl.tool_panel_width(400, 150), 150)


class ShellCommandTests(unittest.TestCase):
    def test_the_panel_runs_the_users_shell_quoted(self) -> None:
        with mock.patch.dict(os.environ, {"SHELL": "/usr/bin/zsh"}):
            self.assertEqual(tl.shell_command(), "/usr/bin/zsh")
        with mock.patch.dict(os.environ, {"SHELL": "/opt/my shell"}):
            self.assertEqual(tl.shell_command(), shlex.quote("/opt/my shell"))
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(tl.shell_command(), "/bin/sh")


class TmuxQuotingTests(unittest.TestCase):
    def test_a_backslash_and_a_double_quote_are_escaped(self) -> None:
        self.assertEqual(tl._tmux_quoted('a"b\\c'), '"a\\"b\\\\c"')

    def test_a_dollar_is_escaped_because_tmux_expands_it_inside_double_quotes(self) -> None:
        self.assertEqual(tl._tmux_quoted("a$HOMEb"), '"a\\$HOMEb"')

    def test_a_hash_is_doubled_for_a_format_expanded_argument_only(self) -> None:
        self.assertEqual(tl._format_literal("x#(touch PWNED)"), "x##(touch PWNED)")
        self.assertEqual(tl._format_literal("a#{pane_id}b"), "a##{pane_id}b")
        self.assertEqual(tl._format_literal("plain"), "plain")

    def test_a_command_line_names_the_action_the_socket_and_the_state_file(self) -> None:
        profile = desk_cli_profile(which=lambda name: "/bin/x")
        line = tl.tool_command_line(["--tool-panel", "toggle"], "sock-1", profile=profile, state_path=Path("/s/active.json"))
        argv = shlex.split(line)
        self.assertEqual(argv[argv.index("--tool-panel") + 1], "toggle")
        self.assertEqual(argv[argv.index("--tmux-socket") + 1], "sock-1")
        self.assertEqual(argv[argv.index("--state-file") + 1], "/s/active.json")

    def test_a_run_shell_command_line_keeps_its_paths_literal_under_format_expansion(self) -> None:
        profile = desk_cli_profile(which=lambda name: "/bin/x")
        line = tl.tool_command_line(["--tool-panel", "toggle"], "sock#{pane_id}", profile=profile,
                                    state_path=Path("/s/x#(touch PWNED)/active.json"))
        expanded = line.replace("##", "#")  # what run-shell's format expansion hands to the shell
        argv = shlex.split(expanded)
        self.assertEqual(argv[argv.index("--state-file") + 1], "/s/x#(touch PWNED)/active.json")
        self.assertEqual(argv[argv.index("--tmux-socket") + 1], "sock#{pane_id}")
        self.assertIn("##(touch PWNED)", line)


class EntryPointTests(unittest.TestCase):
    def test_the_old_tool_choices_are_refused(self) -> None:
        for argv in (["--tool-open", "nano"], ["--tool-panel", "menu"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                entry.main(argv)


class ToolPaneRoleTests(unittest.TestCase):
    def test_a_shell_pane_is_never_a_conversation(self) -> None:
        pane = tl.ConvPane("%3", "@1", False, "", 0, "", tl.TOOL_ROLE, 10, "/x", 5)
        self.assertTrue(pane.tool)
        self.assertFalse(pane.viewer)
        self.assertFalse(hasattr(pane, "margin"))

    def test_the_folder_is_the_one_of_the_shown_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "proj"
            folder.mkdir()
            state = Path(tmp) / "active.json"
            write_active_state(ActiveState(conversation_id="c1", workspace_path=str(folder), title="t", launched_at=now_iso(),
                                           known_ids=(), provider="claude"), state)
            self.assertEqual(tl.tool_folder(state), str(folder))
            self.assertEqual(tl.tool_folder(Path(tmp) / "missing.json"), str(Path.home()))


class ButtonUnitTests(unittest.TestCase):
    """[Set] and [>_] are drawn once: [Set] on the list pane, [>_] on the context pane; a hidden pane hands both to the other."""

    @staticmethod
    def state(settings_home: str = "left", terminal_home: str = "right", open_: bool = False) -> ui.ViewState:
        return ui.ViewState(conversations=[], now=NOW, settings_button=True, terminal_button=True, layout=LAYOUT_COLUMNS,
                            settings_home=settings_home, terminal_home=terminal_home, terminal_open=open_)

    def test_button_homes_places_each_button_once(self) -> None:
        self.assertEqual(ui.button_homes(True, True), ("left", "right"))
        self.assertEqual(ui.button_homes(True, False), ("left", "left"))
        self.assertEqual(ui.button_homes(False, True), ("right", "right"))
        self.assertEqual(ui.button_homes(False, False), ("", ""))

    def test_both_panes_shown_split_the_buttons(self) -> None:
        state = self.state()
        left, right = first_row("left", state, 60), first_row("right", state, 60)
        self.assertIn("[Set]", left)
        self.assertNotIn(ui.TERMINAL_PILL, left)
        self.assertIn(ui.TERMINAL_PILL, right)
        self.assertNotIn("[Set]", right)

    def test_the_open_panel_marks_the_terminal_button_with_a_cross(self) -> None:
        shut = first_row("left", self.state(settings_home="left", terminal_home="left"), 60)
        opened = first_row("left", self.state(settings_home="left", terminal_home="left", open_=True), 60)
        self.assertIn(ui.TERMINAL_PILL, shut)
        self.assertNotIn(CROSS, shut)
        self.assertIn(ui.TERMINAL_OPEN_PILL, opened)

    def test_a_hidden_context_pane_moves_both_buttons_to_the_list(self) -> None:
        state = self.state(settings_home="left", terminal_home="left")
        left, right = first_row("left", state, 60), first_row("right", state, 60)
        self.assertIn("[Set]", left)
        self.assertIn(ui.TERMINAL_PILL, left)
        self.assertNotIn("[Set]", right)
        self.assertNotIn(ui.TERMINAL_PILL, right)

    def test_a_hidden_list_pane_moves_both_buttons_to_the_context_pane(self) -> None:
        state = self.state(settings_home="right", terminal_home="right")
        left, right = first_row("left", state, 60), first_row("right", state, 60)
        self.assertNotIn("[Set]", left)
        self.assertNotIn(ui.TERMINAL_PILL, left)
        self.assertIn("[Set]", right)
        self.assertIn(ui.TERMINAL_PILL, right)

    def test_with_both_panes_hidden_no_button_is_drawn(self) -> None:
        state = self.state(settings_home="", terminal_home="")
        for pane in ("left", "right"):
            row = first_row(pane, state, 60)
            self.assertNotIn("[Set]", row)
            self.assertNotIn(ui.TERMINAL_PILL, row)

    def test_the_terminal_button_drops_first_when_the_row_is_narrow(self) -> None:
        state = self.state(settings_home="left", terminal_home="left")
        self.assertIn(ui.TERMINAL_PILL, first_row("left", state, 28))
        self.assertNotIn(ui.TERMINAL_PILL, first_row("left", state, 27))
        self.assertIn("[Set]", first_row("left", state, 27))  # [Set] stays down to 14 columns
        self.assertIn("[Set]", first_row("left", state, 14))
        self.assertNotIn("[Set]", first_row("left", state, 13))

    def test_a_lone_context_button_needs_fourteen_columns(self) -> None:
        state = self.state(settings_home="", terminal_home="right")
        self.assertIn(ui.TERMINAL_PILL, first_row("right", state, 14))
        self.assertNotIn(ui.TERMINAL_PILL, first_row("right", state, 13))

    def test_hit_tests_follow_the_drawn_buttons(self) -> None:
        state = self.state(settings_home="left", terminal_home="left")
        row = first_row("left", state, 60)
        self.assertEqual(ui.hit_test(state, 60, 30, row.index(ui.TERMINAL_PILL), 0, pane="left"), ui.Hit("terminal"))
        self.assertEqual(ui.hit_test(state, 60, 30, row.index("[Set]"), 0, pane="left"), ui.Hit("settings"))
        self.assertEqual(ui.hit_test(state, 60, 30, 1, 0, pane="left"), ui.Hit("list_header"))

    def test_the_context_pane_title_row_takes_the_terminal_click(self) -> None:
        state = self.state()
        x = first_row("right", state, 60).index(ui.TERMINAL_PILL)
        self.assertEqual(ui.hit_test(state, 60, 30, x, 0, pane="right"), ui.Hit("terminal"))

    def test_the_bottom_strip_holds_the_terminal_button_and_the_list_holds_settings(self) -> None:
        state = ui.ViewState(conversations=[], now=NOW, settings_button=True, terminal_button=True, layout=LAYOUT_BOTTOM,
                             settings_home="left", terminal_home="right")
        strip = first_row("right", state, 60, 2)
        self.assertIn(ui.TERMINAL_PILL, strip)
        self.assertIn("[\u25bc]", strip)
        self.assertNotIn("[Set]", strip)
        self.assertIn("[Set]", first_row("left", state, 60))
        self.assertEqual(ui.hit_test(state, 60, 2, strip.index(ui.TERMINAL_PILL), 0, pane="right"), ui.Hit("terminal"))


class OuterClient:
    """Real SGR mouse clicks and keys, sent into an outer client that is attached to the desk as a terminal would be."""

    def attach_outer(self) -> None:
        self.outer = f"{self.socket}-outer"
        self.addCleanup(subprocess.run, ["tmux", "-L", self.outer, "kill-server"], capture_output=True, check=False)
        subprocess.run(["tmux", "-L", self.outer, "-f", "/dev/null", "new-session", "-d", "-s", "o",
                        "-x", str(self.start_width), "-y", "40",
                        f"env -u TMUX tmux -L {self.socket} attach -t {DESK_CLI_TMUX.session}"],
                       capture_output=True, check=True)
        time.sleep(0.8)

    def click(self, col: int, row: int) -> None:
        for kind in ("M", "m"):  # press, then release
            subprocess.run(["tmux", "-L", self.outer, "send-keys", "-t", "o", "-l", f"\x1b[<0;{col + 1};{row + 1}{kind}"],
                           capture_output=True, check=True)
        time.sleep(0.5)

    def send_key(self, key: str) -> None:
        subprocess.run(["tmux", "-L", self.outer, "send-keys", "-t", "o", key], capture_output=True, check=True)
        time.sleep(0.8)


class ToolPanelTmux:
    """A desk on a private socket with a temporary HOME and XDG dirs. The side panes and the shell run a sleep."""

    layout = LAYOUT_COLUMNS
    start_width = 300

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name) / "home"
        home.mkdir()
        self.folder = str(home)
        env = mock.patch.dict(os.environ, {
            "TMUX_TMPDIR": self._tmp.name, "HOME": self.folder, "CLAUDE_CONFIG_DIR": str(home / ".claude"),
            "XDG_CONFIG_HOME": str(home / ".config"), "XDG_STATE_HOME": str(home / ".state"),
            "XDG_CACHE_HOME": str(home / ".cache"), "XDG_DATA_HOME": str(home / ".local" / "share"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.socket = f"desk-cli-tool-{os.getpid()}-{self.layout}-{time.monotonic_ns()}"
        self.tmux = tl.Tmux(socket=self.socket, names=DESK_CLI_TMUX)
        self.addCleanup(subprocess.run, ["tmux", "-L", self.socket, "kill-server"], capture_output=True, check=False)
        self.profile = desk_cli_profile(which=lambda name: "/bin/x", layout=self.layout)
        self.layout_path = Path(self._tmp.name) / "layout.json"
        self.state = Path(self._tmp.name) / "active.json"
        for stub in (mock.patch.object(tl, "pane_shell_command", side_effect=lambda args, **kw: "sleep 300"),
                     mock.patch.object(tl, "load_conversations", return_value=[]),
                     mock.patch.object(tl, "shell_command", return_value=SHELL_STUB)):
            stub.start()
            self.addCleanup(stub.stop)
        self.panes = tl.create_workspace(self.tmux, self.start_width, 35, None, self.folder, self.state, 15,
                                         self.layout_path, profile=self.profile, viewer=True)
        self.main = self.tmux.run("display-message", "-p", "-t", self.panes.center, "#{window_id}")

    def test_the_shell_joins_at_its_final_width_so_its_prompt_is_not_redrawn(self) -> None:
        with mock.patch.object(self.tmux, "run", wraps=self.tmux.run) as run:
            shell = self.show()
        joins = [call.args for call in run.call_args_list if call.args[0] == "join-pane"]
        self.assertEqual(int(joins[-1][joins[-1].index("-l") + 1]), self.geometry()[shell][2])

    # ----- helpers -----------------------------------------------------------

    def geometry(self) -> dict[str, tuple[int, int, int, int]]:
        """Pane id -> (left, top, width, height) for every pane of the main window."""
        out = self.tmux.run("list-panes", "-t", self.main, "-F", "#{pane_id} #{pane_left} #{pane_top} #{pane_width} #{pane_height}")
        return {pane: tuple(int(value) for value in rest) for pane, *rest in (line.split() for line in out.splitlines())}

    def top_row(self) -> list[str]:
        """Pane ids of the main window's top row, left to right (the bottom strip excluded)."""
        geo = self.geometry()
        strip = geo.get(self.panes.right)
        limit = strip[1] if strip and self.layout == LAYOUT_BOTTOM else None
        return sorted((pane for pane, place in geo.items() if limit is None or place[1] < limit), key=lambda pane: geo[pane][0])

    def shown_tool(self) -> str:
        return tl._tool_pane_in(self.tmux, self.main)

    def opt(self, name: str) -> str:
        return tl._session_option(self.tmux, self.tmux.names.opt(name))

    def show(self) -> str:
        return tl.show_tool(self.tmux, self.folder)

    def hide(self) -> bool:
        return tl.hide_tool(self.tmux)

    def active_pane(self) -> str:
        return self.tmux.run("display-message", "-p", "-t", DESK_CLI_TMUX.session, "#{pane_id}")

    def pane_field(self, pane: str, fmt: str) -> str:
        return self.tmux.run("display-message", "-p", "-t", pane, fmt)

    def resize_window(self, width: int) -> None:
        self.tmux.run("resize-window", "-t", self.main, "-x", str(width), "-y", "35")
        tl.apply_saved_tmux_widths(self.tmux, self.layout_path)

    def save(self) -> bool:
        return tl.save_current_tmux_widths(self.tmux, self.layout_path)


class ColumnsShellTests(ToolPanelTmux, unittest.TestCase):
    layout = LAYOUT_COLUMNS

    def test_the_shell_takes_the_context_panes_place_without_any_margin_pane(self) -> None:
        self.assertEqual(self.top_row(), [self.panes.left, self.panes.center, self.panes.right])
        shell = self.show()
        self.assertEqual(self.shown_tool(), shell)
        self.assertEqual(self.top_row(), [self.panes.left, self.panes.center, shell])
        self.assertEqual(self.pane_field(self.panes.right, "#{window_name}"), "hidden-right")  # collapsed, process kept
        self.assertEqual(tl.shown_sides(self.tmux), (True, False))
        self.assertEqual(self.pane_field(self.main, "#{window_panes}"), "3")

    def test_the_shell_opens_at_the_context_pane_width_and_the_round_trip_keeps_left_and_centre(self) -> None:
        geo = self.geometry()
        left, centre, right = self.panes.left, self.panes.center, self.panes.right
        before = {pane: geo[pane][2] for pane in (left, centre, right)}
        saved = int(self.opt("right_w"))
        shell = self.show()
        geo = self.geometry()
        self.assertEqual(geo[shell][2], saved)
        self.assertEqual(geo[left][2], before[left])
        self.assertEqual(geo[centre][2], self.start_width - before[left] - saved - 2)
        for _cycle in range(3):
            self.assertTrue(self.hide())
            self.assertEqual(self.top_row(), [left, centre, right])
            self.assertTrue(self.show())
        self.assertTrue(self.hide())
        geo = self.geometry()
        self.assertEqual({pane: geo[pane][2] for pane in (left, centre, right)}, before)

    def test_hiding_brings_the_context_pane_back_beside_the_centre_at_its_width(self) -> None:
        saved = int(self.opt("right_w"))
        self.show()
        self.assertTrue(self.hide())
        self.assertEqual(self.top_row(), [self.panes.left, self.panes.center, self.panes.right])
        self.assertEqual(self.geometry()[self.panes.right][2], saved)
        self.assertEqual(self.active_pane(), self.panes.center)

    def test_hiding_again_is_a_no_op(self) -> None:
        self.assertFalse(self.hide())

    def test_a_shell_resize_is_saved_as_the_context_width_and_the_close_keeps_it(self) -> None:
        left_w = self.geometry()[self.panes.left][2]
        shell = self.show()
        self.tmux.run("resize-pane", "-t", shell, "-x", "100")
        self.assertTrue(self.save())
        self.assertEqual(self.opt("right_w"), "100")
        self.assertEqual(read_layout(self.layout_path).right_width, 100)
        geo = self.geometry()
        self.assertEqual(geo[self.panes.left][2], left_w)  # the sidebar did not move
        self.assertEqual(geo[self.panes.center][2], self.start_width - left_w - 100 - 2)
        self.assertTrue(self.hide())
        self.assertEqual(self.geometry()[self.panes.right][2], 100)

    def test_a_context_resize_while_it_shows_is_the_width_the_shell_opens_with(self) -> None:
        self.tmux.run("resize-pane", "-t", self.panes.right, "-x", "90")
        self.assertTrue(self.save())
        shell = self.show()
        self.assertEqual(self.geometry()[shell][2], 90)
        self.assertTrue(self.hide())
        self.assertEqual(self.geometry()[self.panes.right][2], 90)

    def test_the_shell_width_follows_the_window_and_the_left_and_centre_widths_hold(self) -> None:
        self.tmux.run("resize-pane", "-t", self.panes.left, "-x", "60")
        self.assertTrue(self.save())  # the sidebar's width is saved, so a window resize keeps it
        saved = int(self.opt("right_w"))
        shell = self.show()
        for width in (240, 180, 140):
            with self.subTest(width=width):
                self.resize_window(width)
                geo = self.geometry()
                left_w = tl.layout_widths(width, SavedLayout(left_width=60, right_width=saved))[0]
                self.assertEqual(geo[self.panes.left][2], left_w)
                self.assertEqual(geo[shell][2] + geo[self.panes.center][2] + left_w + 2, width)
                self.assertGreaterEqual(geo[self.panes.center][2], tl.CENTER_MIN)
        self.resize_window(self.start_width)
        self.assertEqual(self.geometry()[shell][2], saved)
        self.assertEqual(self.geometry()[self.panes.left][2], 60)
        self.assertTrue(self.hide())
        self.assertEqual(self.geometry()[self.panes.right][2], saved)
        self.assertEqual(self.geometry()[self.panes.left][2], 60)

    def test_the_saved_layout_file_is_not_overwritten_by_a_window_resize_with_the_shell_open(self) -> None:
        self.tmux.run("resize-pane", "-t", self.panes.left, "-x", "60")
        self.assertTrue(self.save())
        self.show()
        self.resize_window(180)
        self.resize_window(self.start_width)
        self.assertEqual(read_layout(self.layout_path).left_width, 60)

    def test_a_narrow_window_keeps_the_centre_and_the_shell_fits(self) -> None:
        self.show()
        self.resize_window(tl.MIN_COLUMNS + 20)
        geo = self.geometry()
        self.assertGreaterEqual(geo[self.panes.center][2], tl.CENTER_MIN)
        self.assertGreaterEqual(geo[self.shown_tool()][2], 1)
        self.resize_window(self.start_width)

    def test_f3_hides_the_shell_and_the_context_stays_collapsed_until_f3_again(self) -> None:
        saved = int(self.opt("right_w"))
        self.show()
        tl.toggle_pane(self.tmux, "right")
        self.assertEqual(self.shown_tool(), "")
        self.assertNotIn(self.panes.right, self.top_row())
        self.assertEqual(self.pane_field(self.panes.right, "#{window_name}"), "hidden-right")
        tl.toggle_pane(self.tmux, "right")
        self.assertEqual(self.top_row()[-1], self.panes.right)
        self.assertEqual(self.geometry()[self.panes.right][2], saved)

    def test_zen_with_the_shell_open_hides_it_and_the_list_pane_too(self) -> None:
        before = {pane: place[2] for pane, place in self.geometry().items()}
        self.show()
        tl.toggle_pane(self.tmux, "zen")
        self.assertEqual(self.shown_tool(), "")
        self.assertNotIn(self.panes.left, self.top_row())
        self.assertNotIn(self.panes.right, self.top_row())
        tl.toggle_pane(self.tmux, "zen")
        self.assertEqual(self.top_row(), [self.panes.left, self.panes.center, self.panes.right])
        after = {pane: place[2] for pane, place in self.geometry().items()}
        self.assertEqual({pane: after[pane] for pane in before}, before)

    def test_a_context_pane_collapsed_before_the_shell_stays_collapsed_when_it_closes(self) -> None:
        tl.toggle_pane(self.tmux, "right")
        self.show()
        self.assertTrue(self.hide())
        self.assertNotIn(self.panes.right, self.top_row())
        self.assertEqual(self.pane_field(self.panes.right, "#{window_name}"), "hidden-right")

    def test_the_sidebar_toggle_keeps_the_shell_on_the_right(self) -> None:
        shell = self.show()
        tl.toggle_pane(self.tmux, "left")
        self.assertEqual(self.top_row(), [self.panes.center, shell])
        tl.toggle_pane(self.tmux, "left")
        self.assertEqual(self.top_row(), [self.panes.left, self.panes.center, shell])

    def test_the_toggle_shows_then_hides_and_reuses_the_folders_shell(self) -> None:
        self.assertEqual(tl.toggle_tool_panel(self.tmux, self.folder), "shown")
        shell = self.shown_tool()
        self.assertEqual(self.pane_field(shell, "#{pane_dead}"), "0")
        self.assertEqual(tl.toggle_tool_panel(self.tmux, self.folder), "hidden")
        self.assertEqual(self.shown_tool(), "")
        self.assertEqual(tl.toggle_tool_panel(self.tmux, self.folder), "shown")
        self.assertEqual(self.shown_tool(), shell)

    def test_each_folder_has_its_own_shell_and_the_first_comes_back(self) -> None:
        first = self.show()
        self.hide()
        other = tempfile.mkdtemp(dir=self._tmp.name)
        second = tl.show_tool(self.tmux, other)
        self.assertNotEqual(second, first)
        folders = {pane.pane_id: pane.tool_dir for pane in tl._session_panes(self.tmux) if pane.tool}
        self.assertEqual(folders[first], self.folder)
        self.assertEqual(folders[second], other)
        self.hide()
        self.assertEqual(tl.show_tool(self.tmux, self.folder), first)

    def test_the_focus_goes_to_the_shell_and_back_to_the_centre(self) -> None:
        shell = self.show()
        self.assertEqual(self.active_pane(), shell)
        self.hide()
        self.assertEqual(self.active_pane(), self.panes.center)

    def test_a_reopened_shell_keeps_its_process(self) -> None:
        first = self.show()
        pid = self.pane_field(first, "#{pane_pid}")
        self.hide()
        self.assertEqual(self.show(), first)
        self.assertEqual(self.pane_field(first, "#{pane_pid}"), pid)

    def test_the_shell_is_never_reclaimed_nor_a_conversation(self) -> None:
        tool = self.show()
        self.assertNotIn(tool, {pane.pane_id for pane in tl.running_agent_panes(self.tmux)})
        self.assertIn(tool, {pane.pane_id for pane in tl.running_tool_panes(self.tmux)})
        self.hide()
        self.tmux.run("set-option", "-p", "-t", tool, self.tmux.names.opt("last_used"), "1")  # looks like a parked conversation
        reclaimed = tl.reclaim_hidden(self.tmux, self.profile.primary, idle_ttl=0, idle_cap=0,
                                      pins_file=Path(self._tmp.name) / "pins.json")
        self.assertEqual(reclaimed, [])
        self.assertEqual(self.pane_field(tool, "#{pane_dead}"), "0")

    def test_a_shell_that_exits_closes_the_panel_and_the_context_pane_comes_back(self) -> None:
        saved = int(self.opt("right_w"))
        with mock.patch.object(tl, "shell_command", return_value="exec sleep 1"):
            self.show()
        self.assertTrue(wait_until(lambda: self.shown_tool() == "" and self.top_row() == [self.panes.left, self.panes.center,
                                                                                           self.panes.right], 20))
        self.assertEqual(self.opt("tool_pane"), "")
        self.assertEqual(self.opt("tool_right"), "")
        self.assertEqual(self.geometry()[self.panes.right][2], saved)

    def test_the_exit_hook_is_bound_to_the_sync_and_the_key_to_the_toggle(self) -> None:
        self.assertIn("--tool-panel toggle", self.tmux.run("list-keys", "-T", "root", "F8"))
        self.assertIn("--tool-panel sync", self.tmux.run("show-hooks", "-g", "pane-exited"))

    def test_a_border_drag_end_saves_the_widths_to_the_layout_file(self) -> None:
        drag_end = self.tmux.run("list-keys", "-T", "root", "MouseDragEnd1Border")
        self.assertIn("--tool-panel save", drag_end)
        self.assertIn(f"--layout-file {self.layout_path}", drag_end)

    def test_restart_keeps_the_shell_alive_and_hidden(self) -> None:
        tool = self.show()
        tl.stop_desk_panes(self.tmux)
        tl.ensure_workspace(self.tmux, self.start_width, 35, 15, self.state, layout_path=self.layout_path,
                            profile=self.profile, provider_given=False)
        self.main = tl.read_workspace_meta(self.tmux).window
        self.assertIn(tool, {pane.pane_id for pane in tl.running_tool_panes(self.tmux)})
        self.assertEqual(self.shown_tool(), "")

    def test_the_reset_key_with_the_shell_open_sets_the_context_width_the_shell_returns_to(self) -> None:
        shell = self.show()
        self.tmux.run("resize-pane", "-t", shell, "-x", "60")
        self.assertTrue(self.save())
        default_right = tl.layout_widths(self.start_width)[2]
        tl.reset_pane_widths(self.tmux, layout_path=self.layout_path)
        self.assertEqual(self.opt("right_w"), str(default_right))
        self.assertEqual(self.geometry()[self.shown_tool()][2], default_right)
        self.assertTrue(self.hide())
        self.assertEqual(self.geometry()[self.panes.right][2], default_right)

    def test_a_saved_shell_width_comes_back_after_a_restart_from_the_layout_file(self) -> None:
        shell = self.show()
        self.tmux.run("resize-pane", "-t", shell, "-x", "60")
        self.assertTrue(self.save())
        self.assertTrue(self.hide())
        tl.stop_desk_panes(self.tmux)
        tl.ensure_workspace(self.tmux, self.start_width, 35, 15, self.state, layout_path=self.layout_path,
                            profile=self.profile, provider_given=False)
        self.main = tl.read_workspace_meta(self.tmux).window
        self.assertTrue(self.show())
        self.assertEqual(self.geometry()[self.shown_tool()][2], 60)

    def test_kill_ends_the_shell(self) -> None:
        self.show()
        tl.kill_workspace(self.tmux)
        self.assertFalse(self.tmux.has_session())


class ColumnsShellRealSidePanesTests(OuterClient, ToolPanelTmux, unittest.TestCase):
    """The real side-pane apps: their resize handling and saved-width logic, real key presses and clicks."""

    layout = LAYOUT_COLUMNS

    def setUp(self) -> None:
        super().setUp()
        self.respawn_side(self.panes.left, tl.sidebar_args(self.state, self.panes.center, None, self.layout_path, None, None))
        self.respawn_side(self.panes.right, tl.right_args(self.state, None, self.layout_path))
        self.assertTrue(wait_until(lambda: "[Set]" in self.title(self.panes.left), 25), self.title(self.panes.left))
        time.sleep(1.0)

    def respawn_side(self, pane: str, args: list[str]) -> None:
        command = REAL_PANE_COMMAND(args, provider=self.profile.primary, socket=self.socket, profile=self.profile, explicit_provider=True)
        self.tmux.run("respawn-pane", "-k", "-t", pane, command)

    def title(self, pane: str) -> str:
        return self.tmux.run("capture-pane", "-p", "-t", pane).split("\n")[0]

    def test_opening_and_closing_does_not_widen_the_list_pane(self) -> None:
        left_before = self.geometry()[self.panes.left][2]
        for _cycle in range(4):
            tl.toggle_tool_panel(self.tmux, self.folder)
            self.assertTrue(wait_until(lambda: self.shown_tool() != "", 8))
            time.sleep(1.5)
            tl.toggle_tool_panel(self.tmux, self.folder)
            self.assertTrue(wait_until(lambda: self.shown_tool() == "", 8))
            time.sleep(1.5)
            self.assertEqual(self.geometry()[self.panes.left][2], left_before)
        layout = read_layout(self.layout_path)
        self.assertIn(layout.left_width, (None, left_before))

    def test_the_f8_key_opens_and_closes_the_panel_without_drift(self) -> None:
        self.attach_outer()
        left_before = self.geometry()[self.panes.left][2]
        for _cycle in range(3):
            self.send_key("F8")
            self.assertTrue(wait_until(lambda: self.shown_tool() != "", 10))
            time.sleep(1.0)
            self.send_key("F8")
            self.assertTrue(wait_until(lambda: self.shown_tool() == "", 10))
            time.sleep(1.0)
        self.assertEqual(self.geometry()[self.panes.left][2], left_before)

    def test_the_list_pane_button_reads_the_cross_while_the_panel_is_open(self) -> None:
        tl.toggle_tool_panel(self.tmux, self.folder)
        self.assertTrue(wait_until(lambda: ui.TERMINAL_OPEN_PILL in self.title(self.panes.left), 12), self.title(self.panes.left))
        tl.toggle_tool_panel(self.tmux, self.folder)
        self.assertTrue(wait_until(lambda: ui.TERMINAL_PILL in self.title(self.panes.right)
                                   and CROSS not in self.title(self.panes.right), 12), self.title(self.panes.right))
        self.assertNotIn(ui.TERMINAL_PILL, self.title(self.panes.left))

    def test_the_shell_exiting_on_its_own_returns_the_button_to_plain(self) -> None:
        with mock.patch.object(tl, "shell_command", return_value="exec sleep 1"):
            tl.toggle_tool_panel(self.tmux, self.folder)
        self.assertTrue(wait_until(lambda: self.shown_tool() == "", 20))
        self.assertTrue(wait_until(lambda: ui.TERMINAL_PILL in self.title(self.panes.right)
                                   and CROSS not in self.title(self.panes.right), 20), self.title(self.panes.right))

    def test_clicking_the_button_opens_the_shell_and_the_list_button_closes_it(self) -> None:
        self.attach_outer()
        col = self.title(self.panes.right).index(ui.TERMINAL_PILL)
        self.click(self.geometry()[self.panes.right][0] + col, 0)
        self.assertTrue(wait_until(lambda: self.shown_tool() != "", 10))
        self.assertTrue(wait_until(lambda: ui.TERMINAL_OPEN_PILL in self.title(self.panes.left), 12), self.title(self.panes.left))
        col = self.title(self.panes.left).index(ui.TERMINAL_OPEN_PILL)
        self.click(self.geometry()[self.panes.left][0] + col, 0)
        self.assertTrue(wait_until(lambda: self.shown_tool() == "", 10))

    def test_collapsing_the_context_pane_moves_both_buttons_to_the_list(self) -> None:
        tl.toggle_pane(self.tmux, "right")
        self.assertTrue(wait_until(lambda: "[Set]" in self.title(self.panes.left) and ui.TERMINAL_PILL in self.title(self.panes.left), 12),
                        self.title(self.panes.left))

    def test_with_the_shell_open_the_list_shows_both_buttons(self) -> None:
        tl.toggle_tool_panel(self.tmux, self.folder)
        self.assertTrue(wait_until(lambda: "[Set]" in self.title(self.panes.left) and ui.TERMINAL_OPEN_PILL in self.title(self.panes.left), 12),
                        self.title(self.panes.left))


class BottomShellTests(ToolPanelTmux, unittest.TestCase):
    """Bottom layout: the shell joins beside the centre in the top row, the strip keeps the full width."""

    layout = LAYOUT_BOTTOM

    def test_the_panel_sits_in_the_top_row_and_the_strip_keeps_the_full_width(self) -> None:
        shell = self.show()
        self.assertEqual(self.top_row(), [self.panes.left, self.panes.center, shell])
        geo = self.geometry()
        self.assertEqual(geo[self.panes.right][2], self.start_width)
        left = tl.bottom_layout_widths(self.start_width)[0]
        shared = self.start_width - left - 2
        self.assertEqual(geo[shell][2], tl.tool_panel_width(shared))
        self.assertEqual(geo[self.panes.center][2], shared - geo[shell][2])

    def test_a_saved_bottom_panel_width_comes_back_on_the_next_show_and_is_kept_in_the_layout_file(self) -> None:
        shell = self.show()
        rule = self.geometry()[shell][2]
        self.tmux.run("resize-pane", "-t", shell, "-x", str(rule + 10))
        self.assertTrue(self.save())
        self.assertEqual(read_layout(self.layout_path).tool_width, rule + 10)
        self.assertTrue(self.hide())
        self.assertTrue(self.show())
        self.assertEqual(self.geometry()[self.shown_tool()][2], rule + 10)

    def test_a_narrow_window_clamps_the_bottom_panel_and_the_saved_width_is_not_overwritten(self) -> None:
        shell = self.show()
        rule = self.geometry()[shell][2]
        self.tmux.run("resize-pane", "-t", shell, "-x", str(rule + 10))
        self.assertTrue(self.save())
        saved = read_layout(self.layout_path).tool_width
        self.resize_window(120)
        shell = self.shown_tool()
        self.assertLess(self.geometry()[shell][2], saved)
        self.tmux.run("resize-pane", "-t", self.panes.left, "-x", "60")
        self.assertTrue(self.save())  # the sidebar's width is saved; the clamped panel is not
        self.assertEqual(read_layout(self.layout_path).tool_width, saved)
        self.assertEqual(read_layout(self.layout_path).left_width, 60)
        self.resize_window(self.start_width)
        self.assertEqual(self.geometry()[self.shown_tool()][2], saved)

    def test_a_saved_bottom_width_comes_back_after_a_restart_from_the_layout_file(self) -> None:
        shell = self.show()
        rule = self.geometry()[shell][2]
        self.tmux.run("resize-pane", "-t", shell, "-x", str(rule + 10))
        self.assertTrue(self.save())
        self.assertTrue(self.hide())
        tl.stop_desk_panes(self.tmux)
        self.tmux.run("set-option", "-u", "-t", self.tmux.names.session, self.tmux.names.opt("tool_w"))  # only the file remains
        tl.ensure_workspace(self.tmux, self.start_width, 35, 15, self.state, layout_path=self.layout_path,
                            profile=self.profile, provider_given=False)
        self.main = tl.read_workspace_meta(self.tmux).window
        self.assertTrue(self.show())
        self.assertEqual(self.geometry()[self.shown_tool()][2], rule + 10)

    def test_the_reset_key_puts_the_bottom_panel_back_on_the_rule_and_forgets_the_saved_width(self) -> None:
        shell = self.show()
        rule = self.geometry()[shell][2]
        self.tmux.run("resize-pane", "-t", shell, "-x", str(rule + 10))
        self.assertTrue(self.save())
        tl.reset_pane_widths(self.tmux, layout_path=self.layout_path)
        self.assertIsNone(read_layout(self.layout_path).tool_width)
        self.assertEqual(self.geometry()[self.shown_tool()][2], rule)
        self.assertTrue(self.hide())
        self.assertTrue(self.show())
        self.assertEqual(self.geometry()[self.shown_tool()][2], rule)


class RealSideDrag(OuterClient, ToolPanelTmux):
    """The real side-pane apps and a shell panel, with real SGR mouse drags of the panel's border sent through an outer client."""

    def setUp(self) -> None:
        super().setUp()
        self.respawn_side(self.panes.left, tl.sidebar_args(self.state, self.panes.center, None, self.layout_path, None, None))
        self.respawn_side(self.panes.right, tl.right_args(self.state, None, self.layout_path))
        self.assertTrue(wait_until(lambda: "[Set]" in self.title(self.panes.left), 25), self.title(self.panes.left))
        time.sleep(1.0)
        self.attach_outer()

    def respawn_side(self, pane: str, args: list[str]) -> None:
        command = REAL_PANE_COMMAND(args, provider=self.profile.primary, socket=self.socket, profile=self.profile, explicit_provider=True)
        self.tmux.run("respawn-pane", "-k", "-t", pane, command)

    def title(self, pane: str) -> str:
        return self.tmux.run("capture-pane", "-p", "-t", pane).split("\n")[0]

    def drag_left_border_of(self, pane: str, columns: int) -> int:
        """Drag the border on the left edge of ``pane`` ``columns`` to the left with SGR press, motion and release; returns the column it ended on."""
        border = self.geometry()[pane][0] - 1
        target = border - columns
        row = 5
        events = [f"\x1b[<0;{border + 1};{row + 1}M"]
        events += [f"\x1b[<32;{col + 1};{row + 1}M" for col in range(border - columns // 3, target - 1, -columns // 3)]
        events += [f"\x1b[<0;{target + 1};{row + 1}m"]
        for event in events:
            subprocess.run(["tmux", "-L", self.outer, "send-keys", "-t", "o", "-l", event], capture_output=True, check=True)
            time.sleep(0.15)
        time.sleep(0.5)
        return target

    def saved_right_option(self) -> str | None:
        return tl._session_option(self.tmux, self.tmux.names.opt("right_w"))


class ColumnsDragSaveTests(RealSideDrag, unittest.TestCase):
    """Columns layout: a drag of the shell's border is the context pane's width, kept in the layout file and on close and reopen."""

    layout = LAYOUT_COLUMNS

    def test_a_mouse_drag_of_the_shell_border_is_saved_and_closing_and_reopening_keep_it(self) -> None:
        self.send_key("F8")
        self.assertTrue(wait_until(lambda: self.shown_tool() != "", 10))
        time.sleep(1.0)
        shell = self.shown_tool()
        before = self.geometry()[shell][2]
        self.drag_left_border_of(shell, 30)
        after = self.geometry()[shell][2]
        self.assertEqual(after, before + 30)
        time.sleep(1.5)
        self.assertEqual(read_layout(self.layout_path).right_width, after)
        self.assertEqual(self.saved_right_option(), str(after))
        self.send_key("F8")
        self.assertTrue(wait_until(lambda: self.shown_tool() == "", 10))
        self.send_key("F8")
        self.assertTrue(wait_until(lambda: self.shown_tool() != "", 10))
        time.sleep(1.0)
        self.assertEqual(self.geometry()[self.shown_tool()][2], after)


class BottomDragSaveTests(RealSideDrag, unittest.TestCase):
    """Bottom layout: a drag of the shell's border is kept as the shell's own width in the layout file, and reopening keeps it."""

    layout = LAYOUT_BOTTOM

    def test_a_mouse_drag_of_the_shell_border_is_saved_and_closing_and_reopening_keep_it(self) -> None:
        self.send_key("F8")
        self.assertTrue(wait_until(lambda: self.shown_tool() != "", 10))
        time.sleep(1.0)
        shell = self.shown_tool()
        before = self.geometry()[shell][2]
        self.drag_left_border_of(shell, 30)
        after = self.geometry()[shell][2]
        self.assertEqual(after, before + 30)
        time.sleep(1.5)
        self.assertEqual(read_layout(self.layout_path).tool_width, after)
        self.send_key("F8")
        self.assertTrue(wait_until(lambda: self.shown_tool() == "", 10))
        self.send_key("F8")
        self.assertTrue(wait_until(lambda: self.shown_tool() != "", 10))
        time.sleep(1.0)
        self.assertEqual(self.geometry()[self.shown_tool()][2], after)


if __name__ == "__main__":
    unittest.main()
