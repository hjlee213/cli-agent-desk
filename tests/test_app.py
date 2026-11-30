"""Tests for the event loop helpers and the agy launcher, with subprocesses mocked out."""

from __future__ import annotations

import os
import pty
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_tui import app as app_mod  # noqa: E402
from agy_tui.app import App, reload_state, tokenize_keys  # noqa: E402
from agy_tui.data import ALL_WORKSPACES, ConversationSummary  # noqa: E402
from agy_tui.ui import ViewState  # noqa: E402


def conv(cid: str, ws: str) -> ConversationSummary:
    return ConversationSummary(cid, f"title {cid}", "", 1, None, ws, "", "CASCADE_RUN_STATUS_IDLE", "")


class KeyTokenTests(unittest.TestCase):
    def test_arrow_keys_in_both_encodings(self) -> None:
        self.assertEqual(tokenize_keys("\x1b[A\x1b[B\x1b[C\x1b[D"), ["up", "down", "right", "left"])
        self.assertEqual(tokenize_keys("\x1bOA\x1bOD"), ["up", "left"])

    def test_plain_text_and_lone_escape(self) -> None:
        self.assertEqual(tokenize_keys("jk한\t"), ["j", "k", "한", "\t"])
        self.assertEqual(tokenize_keys("\x1b"), ["esc"])

    def test_unknown_csi_is_swallowed(self) -> None:
        self.assertEqual(tokenize_keys("\x1b[15~q"), ["q"])


class AppHarness(unittest.TestCase):
    """Creates an App bound to a real pseudo-terminal so termios calls succeed."""

    def setUp(self) -> None:
        self.master, self.slave = pty.openpty()
        self.app = App(interval=15.0, fd=self.slave)
        self.app._saved_attrs = None
        refresh = mock.patch.object(App, "refresh_data")  # never read the real agy database here
        refresh.start()
        self.addCleanup(refresh.stop)
        self.app.state = ViewState(
            conversations=[conv("a", "/w/one"), conv("b", "/w/two"), conv("c", "/w/one")],
            workspaces=[ALL_WORKSPACES, "/w/one", "/w/two"],
        )

    def tearDown(self) -> None:
        os.close(self.master)
        os.close(self.slave)

    def keys(self, *keys: str) -> None:
        for key in keys:
            self.app._handle_key(key)


class NavigationTests(AppHarness):
    def test_selection_moves_and_clamps(self) -> None:
        self.keys("j", "j", "j", "j", "j")
        self.assertEqual(self.app.state.selected, 3)  # New + 3 conversations
        self.keys("k", "k", "k", "k", "k", "k")
        self.assertEqual(self.app.state.selected, 0)

    def test_tab_cycles_focus_and_arrows_scroll_transcript_when_center_focused(self) -> None:
        self.keys("\t")
        self.assertEqual(self.app.state.focus, "center")
        self.keys("k")  # up = see older lines
        self.assertEqual(self.app.state.transcript_scroll, 1)
        self.assertEqual(self.app.state.selected, 0)
        self.keys("K")
        self.assertEqual(self.app.state.transcript_scroll, 1 + app_mod.SCROLL_STEP)
        self.keys("J", "J", "J", "J")
        self.assertEqual(self.app.state.transcript_scroll, 0)
        self.keys("\t", "\t")
        self.assertEqual(self.app.state.focus, "list")

    def test_workspace_cycles_and_resets_selection(self) -> None:
        self.keys("j", "j")
        self.keys("p")
        self.assertEqual(self.app.state.workspace, "/w/one")
        self.assertEqual(self.app.state.selected, 0)
        self.keys("right")
        self.assertEqual(self.app.state.workspace, "/w/two")
        self.keys("right")
        self.assertEqual(self.app.state.workspace, ALL_WORKSPACES)
        self.keys("left")
        self.assertEqual(self.app.state.workspace, "/w/two")

    def test_search_mode_filters_and_escape_clears(self) -> None:
        self.keys("/")
        self.assertTrue(self.app.state.search_mode)
        self.keys("t", "i", "t", "l", "e", " ", "c")  # typing 'c' while searching must not quit
        self.assertEqual(self.app.state.query, "title c")
        self.assertTrue(self.app.state.search_mode)
        self.assertTrue(self.app._running)
        self.keys("\x7f")
        self.assertEqual(self.app.state.query, "title ")
        self.keys("\r")
        self.assertFalse(self.app.state.search_mode)
        self.assertEqual(self.app.state.query, "title ")
        self.keys("/", "esc")
        self.assertEqual(self.app.state.query, "")
        self.assertFalse(self.app.state.search_mode)

    def test_q_and_ctrl_c_quit(self) -> None:
        self.keys("q")
        self.assertFalse(self.app._running)
        self.app._running = True
        self.keys("\x03")
        self.assertFalse(self.app._running)


class LaunchTests(AppHarness):
    def test_resume_runs_agy_with_conversation_id_in_its_workspace(self) -> None:
        self.keys("j")  # select conversation "a" in /w/one (directory may not exist)
        with mock.patch.object(app_mod.subprocess, "run") as run, \
                mock.patch.object(App, "_leave_screen"), mock.patch.object(App, "_enter_screen"):
            self.keys("\r")
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["agy", "-r", "a"])
        self.assertEqual(kwargs["env"]["TERMUX_VERSION"], "1")
        self.assertEqual(kwargs["cwd"], str(Path.home()))  # /w/one does not exist, so home is used

    def test_new_conversation_runs_agy_without_resume_in_existing_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.app.state.workspaces = [ALL_WORKSPACES, tmp]
            self.app.state.workspace_index = 1
            self.app.state.selected = 0
            with mock.patch.object(app_mod.subprocess, "run") as run, \
                    mock.patch.object(App, "_leave_screen"), mock.patch.object(App, "_enter_screen"):
                self.keys("n")
            args, kwargs = run.call_args
            self.assertEqual(args[0], ["agy"])
            self.assertEqual(kwargs["cwd"], tmp)

    def test_missing_agy_binary_reports_a_message_and_restores_screen(self) -> None:
        with mock.patch.object(app_mod.subprocess, "run", side_effect=FileNotFoundError()), \
                mock.patch.object(App, "_leave_screen") as leave, mock.patch.object(App, "_enter_screen") as enter:
            self.keys("n")
        leave.assert_called_once()
        enter.assert_called_once()
        self.assertEqual(self.app.state.message, "agy not found in PATH")

    def test_open_window_without_display_explains_instead_of_spawning(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(app_mod.shutil, "which", return_value="/usr/bin/xfce4-terminal"), \
                mock.patch.object(app_mod.subprocess, "Popen") as popen:
            self.keys("o")
        popen.assert_not_called()
        self.assertIn("xfce4-terminal", self.app.state.message)

    def test_open_window_spawns_detached_terminal_when_possible(self) -> None:
        with mock.patch.dict(os.environ, {"DISPLAY": ":1"}), \
                mock.patch.object(app_mod.shutil, "which", return_value="/usr/bin/xfce4-terminal"), \
                mock.patch.object(app_mod.subprocess, "Popen") as popen:
            self.keys("j", "o")
        command = popen.call_args[0][0]
        self.assertEqual(command[0], "xfce4-terminal")
        self.assertIn("-x", command)
        self.assertEqual(command[command.index("-x") + 1:], ["agy", "-r", "a"])
        self.assertTrue(popen.call_args[1]["start_new_session"])


class SnapshotTests(unittest.TestCase):
    def test_reload_keeps_current_workspace_when_still_present(self) -> None:
        state = ViewState(workspaces=[ALL_WORKSPACES, "/w/one"], workspace_index=1)
        with mock.patch.object(app_mod, "load_conversations", return_value=[conv("a", "/w/one")]), \
                mock.patch.object(app_mod, "discover_workspaces", return_value=[ALL_WORKSPACES, "/w/one"]), \
                mock.patch.object(app_mod, "load_quota", return_value=None):
            reload_state(state)
        self.assertEqual(state.workspace, "/w/one")

    def test_reload_falls_back_to_all_when_workspace_disappears(self) -> None:
        state = ViewState(workspaces=[ALL_WORKSPACES, "/w/gone"], workspace_index=1)
        with mock.patch.object(app_mod, "load_conversations", return_value=[]), \
                mock.patch.object(app_mod, "discover_workspaces", return_value=[ALL_WORKSPACES]), \
                mock.patch.object(app_mod, "load_quota", return_value=None):
            reload_state(state)
        self.assertEqual(state.workspace, ALL_WORKSPACES)


if __name__ == "__main__":
    unittest.main()
