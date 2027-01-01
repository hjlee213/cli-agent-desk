"""Behavioural tests for App mouse handling, the workspace dropdown, and the tmux pane modes."""

from __future__ import annotations

import fcntl
import io
import os
import struct
import sys
import tempfile
import termios
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk.active_state import ActiveState, read_active_state, write_active_state  # noqa: E402
from cli_agent_desk.app import App  # noqa: E402
from cli_agent_desk.data import ALL_WORKSPACES, ConversationSummary  # noqa: E402
from cli_agent_desk.keys import MOUSE_OFF, MOUSE_ON, MouseEvent  # noqa: E402
from cli_agent_desk.ui import BUTTON_ROW, ViewState, _list_header_rows, compute_geometry, render_pane, render_screen  # noqa: E402
from helpers import RUNNING, conv  # noqa: E402

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
COLS, ROWS = 120, 35


class FakeBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str | None, str, list[str]]] = []

    def switch(self, item, workspace, known_ids):
        self.calls.append((item.conversation_id if item else None, workspace, list(known_ids)))


class Harness(unittest.TestCase):
    mode = "standalone"

    def setUp(self) -> None:
        self.master, self.slave = os.openpty()
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
        self._tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self._tmp.name) / "active.json"
        self.bridge = FakeBridge()
        self.app = App(interval=15.0, fd=self.slave, mode=self.mode, bridge=self.bridge, state_path=self.state_path)
        self.app.state = ViewState(
            conversations=[conv("a", "/w/one", status=RUNNING), conv("b", "/w/two"), conv("c", "/w/one")],
            workspaces=[ALL_WORKSPACES, "/w/one", "/w/two"],
            now=NOW,
        )
        for patcher in (
            mock.patch.object(App, "refresh_data"),
            mock.patch.object(App, "_start_quota"),  # never runs the real claude or agy CLI
            mock.patch.object(App, "_size", return_value=(COLS, ROWS)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        run_patch = mock.patch.object(App, "_run_agy")
        self.run_agy = run_patch.start()
        self.addCleanup(run_patch.stop)
        self.stdout = io.StringIO()
        patcher = mock.patch.object(sys, "stdout", self.stdout)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()
        os.close(self.master)
        os.close(self.slave)

    def render(self) -> None:
        # Records list/dropdown offsets the same way the real loop does.
        if self.mode == "standalone":
            render_screen(self.app.state, COLS, ROWS)
        else:
            render_pane(self.mode, self.app.state, COLS, ROWS)

    def click(self, x: int, y: int, button: int = 0) -> None:
        self.app._handle_mouse(MouseEvent(button, x + 1, y + 1, True))

    def release(self, x: int, y: int) -> None:
        self.app._handle_mouse(MouseEvent(0, x + 1, y + 1, False))

    def wheel(self, x: int, y: int, up: bool) -> None:
        self.app._handle_mouse(MouseEvent(64 if up else 65, x + 1, y + 1, True))

    def list_top(self) -> int:
        """Screen row where the list panel starts: under the top bar in the standalone screen."""
        return 1 if self.mode == "standalone" else 0

    def button_y(self) -> int:
        """Screen row of the workspace button."""
        return self.list_top() + BUTTON_ROW

    def item_y(self, index: int) -> int:
        self.render()
        return self.list_top() + _list_header_rows(self.app.state) + 2 * (index - self.app.state.list_offset)


class StandaloneMouseTests(Harness):
    def test_click_focuses_each_column(self) -> None:
        self.click(40, 10)
        self.assertEqual(self.app.state.focus, "center")
        self.click(100, 10)
        self.assertEqual(self.app.state.focus, "right")
        self.click(2, self.item_y(1))
        self.assertEqual(self.app.state.focus, "list")

    def test_release_events_are_ignored(self) -> None:
        self.release(40, 10)
        self.assertEqual(self.app.state.focus, "list")

    def test_single_click_selects_and_double_click_resumes(self) -> None:
        y = self.item_y(2)
        self.click(2, y)
        self.assertEqual(self.app.state.selected, 2)
        self.run_agy.assert_not_called()
        self.click(2, y)  # within the double-click window
        self.run_agy.assert_called_once_with(["-r", "b"], "/w/two")

    def test_slow_second_click_does_not_launch(self) -> None:
        y = self.item_y(1)
        self.click(2, y)
        self.app._last_click = (self.app._last_click[0] - 1.0, self.app._last_click[1])
        self.click(2, y)
        self.run_agy.assert_not_called()

    def test_double_click_on_new_conversation_starts_a_fresh_session(self) -> None:
        y = self.item_y(0)
        self.click(2, y)
        self.click(2, y)
        args, workspace = self.run_agy.call_args[0]
        self.assertEqual(args, [])
        self.assertEqual(workspace, str(Path.home()))

    def test_wheel_scrolls_the_list_view_and_the_transcript_in_centre(self) -> None:
        self.app.state.conversations = [conv(f"c{n}", "/w/one") for n in range(30)]
        self.render()
        self.wheel(2, 10, up=False)
        self.render()
        self.assertEqual(self.app.state.list_offset, 1)
        self.assertEqual(self.app.state.selected, 0)  # the wheel moves the view, not the focus
        self.wheel(2, 10, up=True)
        self.wheel(2, 10, up=True)
        self.render()
        self.assertEqual(self.app.state.list_offset, 0)
        self.wheel(40, 10, up=True)
        self.assertEqual(self.app.state.transcript_scroll, app_mod.WHEEL_LINES)
        self.wheel(40, 10, up=False)
        self.assertEqual(self.app.state.transcript_scroll, 0)

    def test_wheel_stops_at_the_end_and_a_key_brings_the_focus_back_into_view(self) -> None:
        self.app.state.conversations = [conv(f"c{n}", "/w/one") for n in range(30)]
        self.render()
        for _ in range(100):
            self.wheel(2, 10, up=False)
        self.render()
        end = self.app.state.list_offset
        room = compute_geometry(self.app.state, COLS, ROWS).body_h - _list_header_rows(self.app.state)
        self.assertEqual(end, 31 - room // 2)  # New + 30 items, two rows each, as many as fit under the header
        self.assertEqual(self.app.state.selected, 0)
        self.app._handle_key("j")
        self.render()
        self.assertEqual(self.app.state.selected, 1)
        self.assertEqual(self.app.state.list_offset, 1)  # the view followed the focus again

    def test_top_bar_click_refreshes(self) -> None:
        self.click(10, 0)
        self.app.refresh_data.assert_called()
        self.app._start_quota.assert_called()

    def test_right_refresh_row_click_refreshes(self) -> None:
        self.click(100, 2)  # body row 1 is the "Refresh in Xs [r]" line
        self.app.refresh_data.assert_called()

    def test_wheel_on_right_pane_does_nothing(self) -> None:
        before = (self.app.state.selected, self.app.state.transcript_scroll)
        self.wheel(100, 10, up=False)
        self.assertEqual((self.app.state.selected, self.app.state.transcript_scroll), before)


class DropdownTests(Harness):
    def open_by_click(self) -> None:
        self.render()
        self.click(2, self.button_y())  # the Workspace button row

    def test_button_click_opens_and_second_click_closes(self) -> None:
        self.open_by_click()
        self.assertTrue(self.app.state.dropdown_open)
        self.assertEqual(self.app.state.dropdown_cursor, 0)  # the current workspace (ALL), the first row
        self.render()
        self.click(2, self.button_y())
        self.assertFalse(self.app.state.dropdown_open)

    def test_clicking_an_option_applies_the_workspace_and_closes(self) -> None:
        self.open_by_click()
        self.render()
        # Button row is B, top edge B+1, then the search row at B+2, ALL at B+3 and "/w/one" at B+4.
        self.click(2, self.button_y() + 4)
        self.assertFalse(self.app.state.dropdown_open)
        self.assertEqual(self.app.state.workspace, "/w/one")
        self.assertEqual(self.app.state.selected, 0)

    def test_click_outside_closes_without_changing_workspace(self) -> None:
        self.open_by_click()
        self.render()
        self.click(40, 10)  # the centre pane while the dropdown is open
        self.assertFalse(self.app.state.dropdown_open)
        self.assertEqual(self.app.state.workspace, ALL_WORKSPACES)

    def test_wheel_scrolls_the_dropdown_cursor(self) -> None:
        self.open_by_click()
        self.render()
        self.wheel(2, self.button_y() + 3, up=False)  # over the ALL row: the box moves one entry down
        self.assertEqual(self.app.state.dropdown_cursor, 1)  # from ALL (0) to "/w/one"
        self.assertTrue(self.app.state.dropdown_open)

    def test_keyboard_navigation_apply_and_cancel(self) -> None:
        self.app._handle_key("w")
        self.assertTrue(self.app.state.dropdown_open)
        self.app._handle_key("j")
        self.app._handle_key("j")
        self.assertEqual(self.app.state.dropdown_cursor, 2)  # ALL (0), "/w/one" (1), "/w/two" (2)
        self.app._handle_key("k")
        self.app._handle_key("\r")
        self.assertFalse(self.app.state.dropdown_open)
        self.assertEqual(self.app.state.workspace, "/w/one")

        self.app._handle_key("w")
        self.app._handle_key("down")
        self.app._handle_key("esc")
        self.assertFalse(self.app.state.dropdown_open)
        self.assertEqual(self.app.state.workspace, "/w/one")

    def test_dropdown_swallows_normal_keys(self) -> None:
        self.app._handle_key("w")
        self.app._handle_key("n")  # would start a new chat outside the dropdown
        self.run_agy.assert_not_called()
        self.assertTrue(self.app.state.dropdown_open)

    def test_workspace_switch_resets_selection(self) -> None:
        self.app.state.selected = 2
        self.app._handle_key("w")
        self.app._handle_key("down")
        self.app._handle_key("\r")
        self.assertEqual(self.app.state.selected, 0)


class KeyboardAndMouseToggleTests(Harness):
    def test_m_toggles_mouse_tracking_and_writes_matching_sequences(self) -> None:
        self.app._handle_key("m")
        self.assertFalse(self.app.state.mouse_enabled)
        self.assertIn(MOUSE_OFF, self.stdout.getvalue())
        self.app._handle_key("m")
        self.assertTrue(self.app.state.mouse_enabled)
        self.assertIn(MOUSE_ON, self.stdout.getvalue())

    def test_search_mode_still_takes_m_as_text(self) -> None:
        self.app._handle_key("/")
        self.app._handle_key("m")
        self.assertEqual(self.app.state.query, "m")
        self.assertTrue(self.app.state.mouse_enabled)

    def test_enter_and_leave_write_mouse_sequences(self) -> None:
        with mock.patch.object(app_mod.tty, "setraw"), mock.patch.object(app_mod.termios, "tcflush"):
            self.app._enter_screen()
            self.app._leave_screen()
        output = self.stdout.getvalue()
        self.assertIn(MOUSE_ON, output)
        self.assertIn(MOUSE_OFF, output)
        self.assertTrue(output.rfind(MOUSE_OFF) > output.find(MOUSE_ON))

    def test_mouse_disabled_means_enter_skips_mouse_on(self) -> None:
        self.app.state.mouse_enabled = False
        with mock.patch.object(app_mod.tty, "setraw"), mock.patch.object(app_mod.termios, "tcflush"):
            self.app._enter_screen()
        self.assertNotIn(MOUSE_ON, self.stdout.getvalue())


class LeftPaneTests(Harness):
    mode = "left"

    def test_enter_switches_the_centre_pane_instead_of_suspending(self) -> None:
        self.app.state.selected = 1
        self.app._handle_key("\r")
        self.run_agy.assert_not_called()
        self.assertEqual(self.bridge.calls[-1][0], "a")
        self.assertEqual(self.bridge.calls[-1][2], ["a", "b", "c"])

    def test_double_click_switches_and_single_click_only_selects(self) -> None:
        y = self.item_y(2)
        self.click(2, y)
        self.assertEqual(self.bridge.calls, [])
        self.click(2, y)
        self.assertEqual(self.bridge.calls[-1][0], "b")

    def test_single_click_on_new_conversation_button_switches_immediately(self) -> None:
        self.click(2, self.item_y(0))
        self.assertEqual(self.bridge.calls[-1][0], None)
        self.assertEqual(len(self.bridge.calls), 1)

    def test_n_starts_a_new_session_through_the_bridge(self) -> None:
        self.app._handle_key("n")
        self.assertEqual(self.bridge.calls[-1][0], None)
        self.run_agy.assert_not_called()

    def test_left_pane_clicks_use_pane_coordinates(self) -> None:
        self.app.state.selected = 0
        self.app._handle_mouse(MouseEvent(0, 3, 1 + BUTTON_ROW, True))  # the pane's button row (its title row is above)
        self.assertTrue(self.app.state.dropdown_open)
        self.app._handle_mouse(MouseEvent(0, 3, 1 + BUTTON_ROW, True))
        self.assertFalse(self.app.state.dropdown_open)

    def test_bridge_failure_is_reported_not_raised(self) -> None:
        self.bridge.switch = mock.Mock(side_effect=RuntimeError("tmux gone"))
        self.app._handle_key("n")
        self.assertIn("switch failed", self.app.state.message)


class RightPaneTests(Harness):
    mode = "right"

    def test_click_on_refresh_row_refreshes_and_other_clicks_only_focus(self) -> None:
        self.click(3, 1)
        self.app.refresh_data.assert_called()
        self.app.refresh_data.reset_mock()
        self.click(3, 5)
        self.app.refresh_data.assert_not_called()
        self.assertEqual(self.app.state.focus, "right")

    def test_r_refreshes_and_launch_keys_are_ignored(self) -> None:
        self.app._handle_key("n")
        self.app._handle_key("\r")
        self.run_agy.assert_not_called()
        self.assertEqual(self.bridge.calls, [])
        self.app._handle_key("r")
        self.app.refresh_data.assert_called()

    def test_pinned_conversation_follows_the_state_file(self) -> None:
        write_active_state(ActiveState("a", "/w/one", "title a", "2026-11-30T12:00:00+00:00", ()), self.state_path)
        self.app.state.conversations = [conv("a", "/w/one"), conv("b", "/w/two")]
        self.app._sync_pinned(time.monotonic())
        self.assertEqual(self.app.state.pinned.conversation_id, "a")
        self.assertEqual(self.app.state.pinned_note, "")

        write_active_state(ActiveState("b", "/w/two", "title b", "2026-11-30T12:01:00+00:00", ()), self.state_path)
        os.utime(self.state_path, ns=(10**18, 10**18))  # make sure the mtime differs even on coarse clocks
        self.app._sync_pinned(time.monotonic())
        self.assertEqual(self.app.state.pinned.conversation_id, "b")

    def test_unknown_pinned_id_gets_a_placeholder_from_the_state_file(self) -> None:
        write_active_state(ActiveState("zzz", "/w/x", "Brand new", "", ()), self.state_path)
        self.app.state.conversations = []
        self.app._sync_pinned(time.monotonic())
        self.assertEqual(self.app.state.pinned.title, "Brand new")
        self.assertEqual(self.app.state.pinned.workspace_path, "/w/x")

    def test_waiting_for_a_new_conversation_resolves_and_records_it(self) -> None:
        launched = "2026-11-30T12:00:00+00:00"
        write_active_state(ActiveState(None, "/w/two", "new agy session", launched, ("a", "b", "c")), self.state_path)
        fresh = ConversationSummary("new1", "Fresh chat", "", 1, NOW + timedelta(seconds=5), "/w/two", "", "CASCADE_RUN_STATUS_RUNNING", "")
        with mock.patch.object(app_mod, "load_conversations", return_value=[conv("a", "/w/one"), fresh]):
            self.app._sync_pinned(time.monotonic())
        self.assertEqual(self.app.state.pinned.conversation_id, "new1")
        self.assertEqual(read_active_state(self.state_path).conversation_id, "new1")

    def test_waiting_note_is_shown_while_nothing_matches(self) -> None:
        write_active_state(ActiveState(None, "/w/two", "", "2026-11-30T12:00:00+00:00", ("a",)), self.state_path)
        with mock.patch.object(app_mod, "load_conversations", return_value=[conv("a", "/w/one")]):
            self.app._sync_pinned(time.monotonic())
        self.assertIsNone(self.app.state.pinned)
        self.assertIn("Waiting", self.app.state.pinned_note)


if __name__ == "__main__":
    unittest.main()
