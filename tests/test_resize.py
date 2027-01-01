"""Tests for pane-width resizing: standalone deltas and clamping, tmux resize/reset commands, and the keys."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.app import App  # noqa: E402
from cli_agent_desk.data import ALL_WORKSPACES  # noqa: E402
from cli_agent_desk.ui import (  # noqa: E402
    MIN_PANE_WIDTH,
    RESIZE_STEP,
    ViewState,
    compute_geometry,
    render_screen,
    three_column_widths,
)

COLS, ROWS = 120, 35


class FakeTmux:
    """Records argv and answers the queries that reset_pane_widths needs."""

    def __init__(self, panes: str = "%0 0\n%1 32\n%2 89\n", width: str = "120", fail: str = "") -> None:
        self.calls: list[list[str]] = []
        self.panes = panes
        self.width = width
        self.fail = fail

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(argv)
        command = argv[3]
        if self.fail and command == self.fail:
            return subprocess.CompletedProcess(argv, 1, "", "pane gone")
        stdout = ""
        if command == "list-panes":
            stdout = self.panes
        elif command == "display-message":
            stdout = self.width + "\n"
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    def commands(self) -> list[list[str]]:
        return [argv[3:] for argv in self.calls]


WORKSPACE = {"@agy_win": "@0", "@agy_left": "%0", "@agy_center": "%1", "@agy_right": "%2",
             "@agy_left_w": "31", "@agy_right_w": "31"}


class WorkspaceFake(FakeTmux):
    """A FakeTmux for a built desk: its workspace options, and the panes of the main window (``panes``, as list-panes
    prints them with pane id, width and active flag). No shell panel is shown."""

    def __init__(self, panes: str, options: dict[str, str] | None = None, width: str = "120") -> None:
        super().__init__(panes=panes, width=width)
        self.options = dict(WORKSPACE if options is None else options)

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        command, fmt = argv[3], argv[-1]
        if command == "show-options":
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, self.options.get(fmt, "") + "\n", "")
        if command == "display-message" and "#{@" in fmt:  # read_workspace_meta's one call
            self.calls.append(argv)
            names = re.findall(r"#\{(@[^}]+)\}", fmt)
            return subprocess.CompletedProcess(argv, 0, "\t".join(self.options.get(name, "") for name in names) + "\n", "")
        if command == "list-panes" and "#{pane_width}" not in fmt:  # the shell panel's pane lookup: none is shown
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return super().__call__(argv)


class ResetWithWorkspaceTests(unittest.TestCase):
    def test_all_three_panes_are_set_by_identity(self) -> None:
        fake = WorkspaceFake(panes="%0 31 0\n%1 56 1\n%2 31 0\n")
        self.assertEqual(tl.reset_pane_widths(tl.Tmux(runner=fake), total_cols=120), (31, 56, 31))
        self.assertEqual([c for c in fake.commands() if c[0] == "resize-pane"], [
            ["resize-pane", "-t", "%0", "-x", "31"],
            ["resize-pane", "-t", "%2", "-x", "31"],
            ["resize-pane", "-t", "%1", "-x", "56"],
        ])

    def test_a_collapsed_sidebar_is_skipped_and_keeps_the_default_for_its_return(self) -> None:
        fake = WorkspaceFake(panes="%1 88 1\n%2 31 0\n")  # the sidebar %0 waits in its hidden window
        self.assertEqual(tl.reset_pane_widths(tl.Tmux(runner=fake), total_cols=120), (31, 88, 31))
        self.assertIn(["set-option", "-t", tl.SESSION_NAME, "@agy_left_w", "31"], fake.commands())
        self.assertEqual([c for c in fake.commands() if c[0] == "resize-pane"], [
            ["resize-pane", "-t", "%2", "-x", "31"],
            ["resize-pane", "-t", "%1", "-x", "88"],
        ])

    def test_a_collapsed_context_pane_is_skipped_and_keeps_its_default(self) -> None:
        fake = WorkspaceFake(panes="%0 31 0\n%1 88 1\n")
        self.assertEqual(tl.reset_pane_widths(tl.Tmux(runner=fake), total_cols=120), (31, 88, 31))
        self.assertIn(["set-option", "-t", tl.SESSION_NAME, "@agy_right_w", "31"], fake.commands())
        self.assertEqual([c for c in fake.commands() if c[0] == "resize-pane"], [
            ["resize-pane", "-t", "%0", "-x", "31"],
            ["resize-pane", "-t", "%1", "-x", "88"],
        ])


class ThreeColumnClampingTests(unittest.TestCase):
    def test_defaults_match_the_unmodified_layout(self) -> None:
        self.assertEqual(three_column_widths(COLS), (33, 52, 33, 0, 0))
        self.assertEqual(three_column_widths(95), (26, 41, 26, 0, 0))

    def test_deltas_move_width_between_side_and_centre(self) -> None:
        self.assertEqual(three_column_widths(COLS, left_delta=3), (36, 49, 33, 3, 0))
        self.assertEqual(three_column_widths(COLS, right_delta=-3), (33, 55, 30, 0, -3))

    def test_left_is_clamped_to_the_minimum(self) -> None:
        left, centre, right, left_delta, _ = three_column_widths(COLS, left_delta=-500)
        self.assertEqual(left, MIN_PANE_WIDTH)
        self.assertEqual(left_delta, MIN_PANE_WIDTH - 33)  # clamped delta is what callers store
        self.assertEqual(left + centre + right + 2, COLS)

    def test_right_is_clamped_to_the_minimum(self) -> None:
        _, _, right, _, right_delta = three_column_widths(COLS, right_delta=-500)
        self.assertEqual(right, MIN_PANE_WIDTH)
        self.assertEqual(right_delta, MIN_PANE_WIDTH - 33)

    def test_centre_never_drops_below_the_minimum(self) -> None:
        for left_delta, right_delta in [(500, 0), (0, 500), (500, 500), (-500, 500)]:
            with self.subTest(left_delta=left_delta, right_delta=right_delta):
                left, centre, right, _, _ = three_column_widths(95, left_delta, right_delta)
                self.assertGreaterEqual(centre, MIN_PANE_WIDTH)
                self.assertGreaterEqual(left, MIN_PANE_WIDTH)
                self.assertGreaterEqual(right, MIN_PANE_WIDTH)
                self.assertEqual(left + centre + right + 2, 95)

    def test_geometry_uses_the_deltas(self) -> None:
        state = ViewState(left_delta=3, right_delta=-3)
        geo = compute_geometry(state, COLS, ROWS)
        self.assertEqual(geo.columns, [("list", 0, 36), ("center", 37, 52), ("right", 90, 30)])

    def test_geometry_clamps_out_of_range_deltas_without_crashing(self) -> None:
        state = ViewState(left_delta=-999)
        geo = compute_geometry(state, COLS, ROWS)
        self.assertEqual(geo.columns[0][2], MIN_PANE_WIDTH)


class StandaloneKeyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.master, self.slave = os.openpty()
        self.app = App(interval=15.0, fd=self.slave)
        self.app.state = ViewState(workspaces=[ALL_WORKSPACES], now=None)
        size = mock.patch.object(App, "_size", return_value=(COLS, ROWS))
        size.start()
        self.addCleanup(size.stop)

    def tearDown(self) -> None:
        os.close(self.master)
        os.close(self.slave)

    def keys(self, *keys: str) -> None:
        for key in keys:
            self.app._handle_key(key)

    def test_brackets_adjust_the_left_delta_by_three_columns(self) -> None:
        self.keys("]")
        self.assertEqual((self.app.state.left_delta, self.app.state.right_delta), (3, 0))
        self.keys("[", "[")
        self.assertEqual((self.app.state.left_delta, self.app.state.right_delta), (-3, 0))

    def test_brackets_adjust_the_right_delta_when_right_has_focus(self) -> None:
        self.keys("\t", "\t")  # list -> centre -> right
        self.assertEqual(self.app.state.focus, "right")
        self.keys("]")
        self.assertEqual((self.app.state.left_delta, self.app.state.right_delta), (0, 3))
        self.keys("[")
        self.assertEqual(self.app.state.right_delta, 0)

    def test_centre_focus_still_adjusts_the_left_delta(self) -> None:
        self.keys("\t")
        self.keys("]")
        self.assertEqual((self.app.state.left_delta, self.app.state.right_delta), (3, 0))

    def test_equals_resets_both_deltas(self) -> None:
        self.keys("]", "\t", "\t", "]", "]")
        self.assertNotEqual((self.app.state.left_delta, self.app.state.right_delta), (0, 0))
        self.keys("=")
        self.assertEqual((self.app.state.left_delta, self.app.state.right_delta), (0, 0))
        self.assertIn("reset", self.app.state.message)

    def test_repeated_presses_stop_at_the_clamp(self) -> None:
        for _ in range(60):
            self.keys("]")
        self.assertEqual(self.app.state.left_delta, 78 - 33)  # widest left pane: 120 - 20 (centre) - 20 (right) - 2
        for _ in range(60):
            self.keys("[")
        self.assertEqual(self.app.state.left_delta, MIN_PANE_WIDTH - 33)

    def test_narrow_terminal_reports_instead_of_changing_widths(self) -> None:
        with mock.patch.object(App, "_size", return_value=(80, 24)):
            self.keys("]")
        self.assertEqual(self.app.state.left_delta, 0)
        self.assertIn("95+ column", self.app.state.message)

    def test_brackets_are_text_while_searching_and_ignored_in_the_dropdown(self) -> None:
        self.keys("/", "[")
        self.assertEqual(self.app.state.query, "[")
        self.assertEqual(self.app.state.left_delta, 0)
        self.app.state.search_mode = False
        self.keys("w", "]")
        self.assertEqual(self.app.state.left_delta, 0)
        self.assertTrue(self.app.state.dropdown_open)

    def test_resized_layout_is_what_renders(self) -> None:
        self.keys("]", "]", "]")
        frame = render_screen(self.app.state, COLS, ROWS)
        self.assertEqual(len(frame.split("\n")), ROWS)
        geo = compute_geometry(self.app.state, COLS, ROWS)
        self.assertEqual(geo.columns[0][2], 42)


class TmuxResizeCommandTests(unittest.TestCase):
    def test_resize_pane_builds_the_directional_command(self) -> None:
        fake = FakeTmux()
        tl.Tmux(runner=fake).resize_pane("%1", "R")
        self.assertEqual(fake.calls[0], ["tmux", "-L", "cli-agent-desk-agy", "resize-pane", "-t", "%1", "-R", "3"])

    def test_resize_pane_accepts_dash_prefixed_and_custom_amounts(self) -> None:
        fake = FakeTmux()
        tmux = tl.Tmux(runner=fake)
        tmux.resize_pane("%0", "-L", 5)
        tmux.resize_pane("%2", "r", amount=RESIZE_STEP)
        self.assertEqual(fake.commands(), [
            ["resize-pane", "-t", "%0", "-L", "5"],
            ["resize-pane", "-t", "%2", "-R", "3"],
        ])

    def test_resize_pane_rejects_bad_directions_and_amounts(self) -> None:
        tmux = tl.Tmux(runner=FakeTmux())
        with self.assertRaises(ValueError):
            tmux.resize_pane("%1", "X")
        with self.assertRaises(ValueError):
            tmux.resize_pane("%1", "L", 0)

    def test_resize_failure_surfaces_as_tmux_error(self) -> None:
        tmux = tl.Tmux(runner=FakeTmux(fail="resize-pane"))
        with self.assertRaises(tl.TmuxError):
            tmux.resize_pane("%9", "L")

    def test_reset_sets_left_right_then_centre_by_pane_position(self) -> None:
        fake = FakeTmux(panes="%5 0\n%7 89\n%6 32\n")  # order from tmux is not positional
        widths = tl.reset_pane_widths(tl.Tmux(runner=fake))
        self.assertEqual(widths, (31, 56, 31))
        resizes = [c for c in fake.commands() if c[0] == "resize-pane"]
        self.assertEqual(resizes, [
            ["resize-pane", "-t", "%5", "-x", "31"],
            ["resize-pane", "-t", "%7", "-x", "31"],
            ["resize-pane", "-t", "%6", "-x", "56"],
        ])

    def test_reset_reads_the_window_width_unless_given(self) -> None:
        fake = FakeTmux(width="100")
        widths = tl.reset_pane_widths(tl.Tmux(runner=fake))
        self.assertEqual(widths, tl.layout_widths(100))
        self.assertIn(["display-message", "-p", "-t", "agy-desk", "#{window_width}"], fake.commands())

        fake = FakeTmux()
        tl.reset_pane_widths(tl.Tmux(runner=fake), total_cols=120)
        self.assertFalse([c for c in fake.commands() if c[0] == "display-message"])

    def test_reset_needs_exactly_three_panes(self) -> None:
        with self.assertRaises(tl.TmuxError):
            tl.reset_pane_widths(tl.Tmux(runner=FakeTmux(panes="%0 0\n%1 40\n")), total_cols=120)


class PaneModeKeyTests(unittest.TestCase):
    def make_app(self, mode: str, fake: FakeTmux) -> App:
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        app = App(interval=15.0, fd=slave, mode=mode, tmux=tl.Tmux(runner=fake))
        app.state = ViewState(workspaces=[ALL_WORKSPACES], now=None)
        patcher = mock.patch.object(App, "refresh_data")
        patcher.start()
        self.addCleanup(patcher.stop)
        return app

    def test_left_pane_brackets_resize_the_active_pane(self) -> None:
        fake = FakeTmux()
        app = self.make_app("left", fake)
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%0"}):
            app._handle_key("]")
            app._handle_key("[")
        self.assertEqual(fake.commands(), [
            ["resize-pane", "-t", "%0", "-R", "3"],
            ["resize-pane", "-t", "%0", "-L", "3"],
        ])

    def test_right_pane_brackets_use_the_same_directions_on_the_monitor(self) -> None:
        fake = FakeTmux()
        app = self.make_app("right", fake)
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%2"}):
            app._handle_key("[")  # widens the monitor by moving its left edge left
            app._handle_key("]")  # narrows it by moving its right edge left
        self.assertEqual(fake.commands(), [
            ["resize-pane", "-t", "%2", "-L", "3"],
            ["resize-pane", "-t", "%2", "-R", "3"],
        ])

    def test_equals_resets_all_three_panes(self) -> None:
        fake = FakeTmux()
        app = self.make_app("left", fake)
        app._handle_key("=")
        self.assertIn(["resize-pane", "-t", "%2", "-x", "31"], fake.commands())
        self.assertIn("pane widths reset to 31/56/31 columns", app.state.message)

    def test_missing_pane_environment_is_reported_not_run(self) -> None:
        fake = FakeTmux()
        app = self.make_app("left", fake)
        with mock.patch.dict(os.environ, {}, clear=True):
            app._handle_key("]")
        self.assertEqual(fake.calls, [])
        self.assertIn("TMUX_PANE", app.state.message)

    def test_tmux_failures_are_notified_and_never_raise(self) -> None:
        fake = FakeTmux(fail="resize-pane")
        app = self.make_app("left", fake)
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%0"}):
            app._handle_key("]")
        self.assertIn("resize failed", app.state.message)

        fake = FakeTmux(fail="resize-pane")
        app = self.make_app("left", fake)
        app._handle_key("=")  # reset path goes through list-panes/resize-pane; the reset itself fails
        self.assertIn("resize failed", app.state.message)

    def test_missing_tmux_binary_is_reported(self) -> None:
        def boom(argv):
            raise FileNotFoundError("tmux")

        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        app = App(interval=15.0, fd=slave, mode="left", tmux=tl.Tmux(runner=boom))
        app.state = ViewState(workspaces=[ALL_WORKSPACES], now=None)
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%0"}):
            app._handle_key("]")
        self.assertIn("resize failed", app.state.message)

    def test_pane_modes_do_not_touch_the_standalone_deltas(self) -> None:
        app = self.make_app("left", FakeTmux())
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%0"}):
            app._handle_key("]")
        self.assertEqual((app.state.left_delta, app.state.right_delta), (0, 0))


if __name__ == "__main__":
    unittest.main()
