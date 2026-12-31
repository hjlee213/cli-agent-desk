"""Collapse / expand of the side panes: key parsing, standalone geometry, pills, and App routing."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.app import App  # noqa: E402
from cli_agent_desk.data import ALL_WORKSPACES  # noqa: E402
from cli_agent_desk.keys import incomplete_tail, tokenize_keys  # noqa: E402
from cli_agent_desk.ui import (  # noqa: E402
    BUTTON_ROW,
    ViewState,
    compute_geometry,
    display_width,
    hit_test,
    render_pane,
    render_screen,
    strip_ansi,
    top_pills,
)

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def state(**overrides) -> ViewState:
    base = dict(workspaces=[ALL_WORKSPACES], now=NOW, refresh_in=5)
    base.update(overrides)
    return ViewState(**base)


class FunctionKeyTests(unittest.TestCase):
    def test_f2_to_f4_in_ss3_and_csi_forms(self) -> None:
        self.assertEqual(tokenize_keys("\x1bOQ\x1bOR\x1bOS"), ["f2", "f3", "f4"])
        self.assertEqual(tokenize_keys("\x1b[12~\x1b[13~\x1b[14~"), ["f2", "f3", "f4"])

    def test_alt_digits(self) -> None:
        self.assertEqual(tokenize_keys("\x1b1\x1b2\x1b0"), ["alt_1", "alt_2", "alt_0"])

    def test_function_keys_mix_with_text_and_mouse(self) -> None:
        from cli_agent_desk.keys import MouseEvent

        keys = tokenize_keys("j\x1b[12~\x1b[<0;3;4Mk\x1b1x")
        self.assertEqual(keys[0], "j")
        self.assertEqual(keys[1], "f2")
        self.assertIsInstance(keys[2], MouseEvent)
        self.assertEqual(keys[3:], ["k", "alt_1", "x"])

    def test_split_csi_tilde_sequence_is_held_until_complete(self) -> None:
        text = "ab\x1b[12"
        self.assertEqual(incomplete_tail(text), 2)
        self.assertEqual(incomplete_tail("\x1b[12~"), len("\x1b[12~"))

    def test_unrelated_escape_sequences_still_parse(self) -> None:
        self.assertEqual(tokenize_keys("\x1b[A\x1b"), ["up", "esc"])


class StandaloneGeometryTests(unittest.TestCase):
    def columns(self, cols: int, show_left: bool, show_right: bool, focus: str = "list") -> list:
        return compute_geometry(state(show_left=show_left, show_right=show_right, focus=focus), cols, 35).columns

    def test_all_four_visibility_combinations_at_120_columns(self) -> None:
        self.assertEqual(self.columns(120, True, True), [("list", 0, 33), ("center", 34, 52), ("right", 87, 33)])
        self.assertEqual(self.columns(120, False, True), [("center", 0, 86), ("right", 87, 33)])
        self.assertEqual(self.columns(120, True, False), [("list", 0, 33), ("center", 34, 86)])
        self.assertEqual(self.columns(120, False, False), [("center", 0, 120)])

    def test_hidden_columns_leave_no_gap_and_cover_the_width(self) -> None:
        for show_left, show_right in [(True, True), (False, True), (True, False), (False, False)]:
            with self.subTest(show_left=show_left, show_right=show_right):
                cols = self.columns(120, show_left, show_right)
                covered = sum(width for _name, _x, width in cols) + (len(cols) - 1)
                self.assertEqual(covered, 120)
                for (_n1, x1, w1), (_n2, x2, _w2) in zip(cols, cols[1:]):
                    self.assertEqual(x2, x1 + w1 + 1)

    def test_centre_follows_the_side_panel_deltas_when_both_shown(self) -> None:
        geo = compute_geometry(state(left_delta=3, right_delta=-3), 120, 35)
        self.assertEqual(geo.columns, [("list", 0, 36), ("center", 37, 52), ("right", 90, 30)])

    def test_narrow_layouts_honour_hidden_panels(self) -> None:
        two = compute_geometry(state(show_left=False), 70, 24).columns
        self.assertEqual(two, [("center", 0, 70)])
        one = compute_geometry(state(focus="list", show_left=False), 40, 20).columns
        self.assertEqual(one, [("center", 0, 40)])
        two_shown = compute_geometry(state(), 70, 24).columns
        self.assertEqual([name for name, _x, _w in two_shown], ["list", "center"])

    def test_frames_fit_every_visibility_combination(self) -> None:
        for show_left, show_right in [(True, True), (False, True), (True, False), (False, False)]:
            for cols, rows in [(120, 35), (95, 28), (70, 24), (40, 12)]:
                with self.subTest(show_left=show_left, show_right=show_right, cols=cols, rows=rows):
                    frame = render_screen(state(show_left=show_left, show_right=show_right), cols, rows)
                    lines = frame.split("\n")
                    self.assertLessEqual(len(lines), rows)
                    for line in lines:
                        self.assertLessEqual(display_width(line), cols)


class PillHitTests(unittest.TestCase):
    def test_top_bar_pill_labels_follow_visibility(self) -> None:
        self.assertEqual(top_pills(state()), (" [« Left] ", " [Right »] "))
        self.assertEqual(top_pills(state(show_left=False, show_right=False)), (" [◀ Left] ", " [Context ▶] "))

    def test_top_bar_clicks_toggle_the_side_panels(self) -> None:
        s = state()
        left_w = display_width(top_pills(s)[0])
        self.assertEqual(hit_test(s, 120, 35, 0, 0).kind, "collapse_left")
        self.assertEqual(hit_test(s, 120, 35, left_w - 1, 0).kind, "collapse_left")
        self.assertEqual(hit_test(s, 120, 35, left_w, 0).kind, "top")
        self.assertEqual(hit_test(s, 120, 35, 119, 0).kind, "collapse_right")
        self.assertEqual(hit_test(s, 120, 35, 60, 0).kind, "top")

    def test_top_bar_pills_still_hit_when_collapsed(self) -> None:
        s = state(show_left=False, show_right=False)
        self.assertEqual(hit_test(s, 120, 35, 2, 0).kind, "collapse_left")
        self.assertEqual(hit_test(s, 120, 35, 118, 0).kind, "collapse_right")

    def test_left_pane_header_pill_is_flush_right(self) -> None:
        s = state()
        width = 32
        self.assertEqual(hit_test(s, width, 30, width - 1, 0, pane="left").kind, "collapse_left")
        self.assertEqual(hit_test(s, width, 30, width - 3, 0, pane="left").kind, "collapse_left")
        self.assertEqual(hit_test(s, width, 30, 0, 0, pane="left").kind, "list_header")  # the title row, left of the pill
        self.assertEqual(hit_test(s, width, 30, width - 4, 0, pane="left").kind, "list_header")
        self.assertEqual(hit_test(s, width, 30, 0, BUTTON_ROW, pane="left").kind, "button")

    def test_right_pane_header_pill_and_refresh_row(self) -> None:
        s = state()
        self.assertEqual(hit_test(s, 28, 24, 27, 0, pane="right").kind, "collapse_right")
        self.assertEqual(hit_test(s, 28, 24, 2, 0, pane="right").kind, "right")
        self.assertEqual(hit_test(s, 28, 24, 2, 1, pane="right").kind, "right_refresh")

    def test_pills_are_not_drawn_in_standalone_panels(self) -> None:
        frame = strip_ansi(render_screen(state(), 120, 35))
        body = frame.split("\n")[1:]
        self.assertFalse(any("[«]" in line or "[»]" in line for line in body))

    def test_pane_headers_show_their_pill(self) -> None:
        self.assertIn("[«]", strip_ansi(render_pane("left", state(), 32, 30)))
        self.assertIn("[»]", strip_ansi(render_pane("right", state(), 28, 24)))

    def test_very_narrow_pane_drops_the_pill_but_still_fits(self) -> None:
        frame = render_pane("left", state(), 5, 6)
        self.assertEqual(len(frame.split("\n")), 6)
        self.assertEqual(hit_test(state(), 5, 6, 4, BUTTON_ROW, pane="left").kind, "button")


class AppStandaloneTests(unittest.TestCase):
    def make_app(self, **state_overrides) -> App:
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        app = App(interval=15.0, fd=slave)
        app.state = state(workspaces=[ALL_WORKSPACES], **state_overrides)
        size = mock.patch.object(App, "_size", return_value=(120, 35))
        size.start()
        self.addCleanup(size.stop)
        return app

    def test_f2_and_alt_1_toggle_the_sidebar(self) -> None:
        app = self.make_app()
        app._handle_key("f2")
        self.assertFalse(app.state.show_left)
        app._handle_key("alt_1")
        self.assertTrue(app.state.show_left)

    def test_f3_and_alt_2_toggle_the_context_panel(self) -> None:
        app = self.make_app()
        app._handle_key("f3")
        self.assertFalse(app.state.show_right)
        app._handle_key("alt_2")
        self.assertTrue(app.state.show_right)

    def test_f4_and_alt_0_toggle_zen_both_ways(self) -> None:
        app = self.make_app()
        app._handle_key("f4")
        self.assertEqual((app.state.show_left, app.state.show_right), (False, False))
        app._handle_key("alt_0")
        self.assertEqual((app.state.show_left, app.state.show_right), (True, True))

    def test_zen_hides_both_when_only_one_is_visible(self) -> None:
        app = self.make_app(show_right=False)
        app._handle_key("f4")
        self.assertEqual((app.state.show_left, app.state.show_right), (False, False))

    def test_focus_moves_off_a_hidden_panel(self) -> None:
        app = self.make_app(focus="list")
        app._handle_key("f2")
        self.assertEqual(app.state.focus, "center")
        app = self.make_app(focus="right")
        app._handle_key("f3")
        self.assertEqual(app.state.focus, "center")

    def test_hidden_panel_keeps_its_resize_deltas(self) -> None:
        app = self.make_app(left_delta=6)
        app._handle_key("f2")
        app._handle_key("f2")
        self.assertEqual(app.state.left_delta, 6)

    def test_pill_click_toggles_the_matching_panel(self) -> None:
        app = self.make_app()
        app._handle_mouse(_click(1, 1))  # top-left pill
        self.assertFalse(app.state.show_left)
        app._handle_mouse(_click(118, 1))  # top-right pill
        self.assertFalse(app.state.show_right)

    def test_toggles_report_what_happened(self) -> None:
        app = self.make_app()
        app._handle_key("f2")
        self.assertIn("sidebar hidden", app.state.message)
        app._handle_key("f4")
        self.assertIn("zen: side panes hidden", app.state.message)
        app._handle_key("f4")
        self.assertIn("both side panes shown", app.state.message)


class AppTmuxRoutingTests(unittest.TestCase):
    def make_app(self, mode: str, tmux: tl.Tmux | None = None) -> App:
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        app = App(interval=15.0, fd=slave, mode=mode, tmux=tmux)
        app.state = state()
        size = {"left": (32, 30), "right": (28, 24)}.get(mode, (120, 35))  # the pane sizes used below
        patcher = mock.patch.object(App, "_size", return_value=size)
        patcher.start()
        self.addCleanup(patcher.stop)
        return app

    def test_keys_in_pane_modes_call_toggle_pane(self) -> None:
        client = tl.Tmux(runner=lambda argv: None)
        for mode, key, target in [
            ("left", "f2", "left"),
            ("right", "alt_2", "right"),
            ("left", "f4", "zen"),
            ("right", "alt_0", "zen"),
        ]:
            with self.subTest(mode=mode, key=key):
                app = self.make_app(mode, tmux=client)
                with mock.patch.object(app_mod, "toggle_pane") as toggle:
                    app._handle_key(key)
                toggle.assert_called_once_with(client, target)

    def test_pane_pill_clicks_toggle_their_own_pane(self) -> None:
        client = tl.Tmux(runner=lambda argv: None)
        app = self.make_app("left", tmux=client)
        with mock.patch.object(app_mod, "toggle_pane") as toggle:
            app._handle_mouse(_pane_click(app, 30, 0))  # left pane header pill
        toggle.assert_called_once_with(client, "left")

        app = self.make_app("right", tmux=client)
        with mock.patch.object(app_mod, "toggle_pane") as toggle:
            app._handle_mouse(_pane_click(app, 27, 0))  # right pane header pill
        toggle.assert_called_once_with(client, "right")

    def test_pane_mode_does_not_change_standalone_flags(self) -> None:
        app = self.make_app("left", tmux=tl.Tmux(runner=lambda argv: None))
        with mock.patch.object(app_mod, "toggle_pane"):
            app._handle_key("f2")
        self.assertTrue(app.state.show_left)

    def test_tmux_failures_are_notified_not_raised(self) -> None:
        def failing(argv):
            return subprocess.CompletedProcess(argv, 1, "", "no session")

        app = self.make_app("left", tmux=tl.Tmux(runner=failing))
        app._handle_key("f2")
        self.assertIn("pane toggle failed", app.state.message)
        self.assertIn("no session", app.state.message)


def _click(col: int, row: int):
    from cli_agent_desk.keys import MouseEvent

    return MouseEvent(0, col, row, True)


def _pane_click(app: App, x: int, y: int):
    from cli_agent_desk.keys import MouseEvent

    return MouseEvent(0, x + 1, y + 1, True)


if __name__ == "__main__":
    unittest.main()
