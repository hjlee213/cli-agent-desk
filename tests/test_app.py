"""Tests for the event loop helpers and the agy launcher, with subprocesses mocked out."""

from __future__ import annotations

import io
import os
import pty
import signal
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import ui as ui_mod  # noqa: E402
from cli_agent_desk.active_state import ActiveState, now_iso, write_active_state  # noqa: E402
from cli_agent_desk.app import App, reload_state, tokenize_keys  # noqa: E402
from cli_agent_desk.data import ALL_WORKSPACES, ContextStats, ConversationSummary  # noqa: E402
from cli_agent_desk.providers.agy import AgyProvider  # noqa: E402
from cli_agent_desk.providers.claude import ClaudeProvider  # noqa: E402
from cli_agent_desk.ui import ViewState, clamp_selection, selected_item  # noqa: E402
from helpers import conv  # noqa: E402
from test_new_session import SessionFake  # noqa: E402  (claude-like provider: the id is known at launch)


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
        self.refresh_patch = mock.patch.object(App, "refresh_data")  # never read the real agy database here
        self.refresh_patch.start()
        self.addCleanup(self.refresh_patch.stop)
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

    def test_q_does_not_quit_but_ctrl_c_does(self) -> None:
        self.keys("q", "Q")
        self.assertTrue(self.app._running)
        self.keys("w")  # dropdown list: q must not quit here either
        self.keys("q", "Q")
        self.assertTrue(self.app._running)
        self.assertTrue(self.app.state.dropdown_open)
        self.app.state.hidden_workspaces = ("/w/two",)
        self.keys("H")  # dropdown hidden list
        self.assertEqual(self.app.state.dropdown_mode, "hidden")
        self.keys("q", "Q")
        self.assertTrue(self.app._running)
        self.keys("\x03")
        self.assertFalse(self.app._running)


class LaunchTests(AppHarness):
    def test_resume_runs_agy_with_conversation_id_in_its_workspace(self) -> None:
        self.keys("j")  # select conversation "a" in /w/one (directory may not exist)
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch("cli_agent_desk.data.is_termux", return_value=True), \
                mock.patch.object(app_mod.subprocess, "run") as run, \
                mock.patch.object(App, "_leave_screen"), mock.patch.object(App, "_enter_screen"):
            self.keys("\r")
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["agy", "-r", "a"])
        self.assertEqual(kwargs["env"]["TERMUX_VERSION"], "1")
        self.assertEqual(kwargs["cwd"], str(Path.home()))  # /w/one does not exist, so home is used

    def test_non_termux_launch_omits_termux_version(self) -> None:
        self.keys("j")
        with mock.patch.dict(os.environ, {"DISPLAY": ":1"}, clear=True), \
                mock.patch("cli_agent_desk.data.is_termux", return_value=False), \
                mock.patch.object(app_mod.subprocess, "run") as run, \
                mock.patch.object(app_mod.shutil, "which", return_value="/usr/bin/xfce4-terminal"), \
                mock.patch.object(app_mod.subprocess, "Popen") as popen, \
                mock.patch.object(App, "_leave_screen"), mock.patch.object(App, "_enter_screen"):
            self.keys("\r", "o")
        self.assertNotIn("TERMUX_VERSION", run.call_args.kwargs["env"])
        self.assertNotIn("TERMUX_VERSION", popen.call_args.kwargs["env"])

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


class QuotaHintReloadTests(unittest.TestCase):
    def test_hint_follows_whether_the_quota_cache_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            quota = Path(tmp) / "quota.json"
            provider = ClaudeProvider(claude_dir=Path(tmp) / "c", state_dir=Path(tmp) / "s", quota_path=quota)
            state = ViewState()
            reload_state(state, provider)
            self.assertEqual((state.quota, state.quota_hint), (None, app_mod.QUOTA_NOT_SET_UP))
            quota.write_text("{}", encoding="utf-8")  # the hook ran, but there are no figures yet
            reload_state(state, provider)
            self.assertEqual((state.quota, state.quota_hint), (None, ""))
            quota.write_text('{"five_hour": {"used_pct": 10}}', encoding="utf-8")
            reload_state(state, provider)
            self.assertEqual((state.quota.five_hour_remaining_pct, state.quota_hint), (90.0, ""))


def fake_transcript(calls: list[tuple[str, bool]]):
    """Stands in for load_transcript: records each call and returns empty messages."""
    def load(conv_id: str, stats_only: bool = False, provider=None):
        calls.append((conv_id, stats_only))
        return [], ContextStats(conversation_id=conv_id)
    return load


class PaneTranscriptTests(AppHarness):
    """Only the panes that show a transcript read one, and the context monitor reads stats only."""

    def setUp(self) -> None:
        super().setUp()
        self.calls: list[tuple[str, bool]] = []
        load = mock.patch.object(app_mod, "load_transcript", side_effect=fake_transcript(self.calls))
        load.start()
        self.addCleanup(load.stop)

    def test_sidebar_never_reads_a_transcript(self) -> None:
        self.app.mode = "left"
        self.app._sync()
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.app.state.transcript)

    def test_context_monitor_reads_stats_only(self) -> None:
        self.app.mode = "right"
        self.app.state.pinned = conv("a", "/w/one")
        with mock.patch.object(self.app, "_sync_pinned"):
            self.app._sync()
        self.assertEqual(self.calls, [("a", True)])

    def test_standalone_reads_the_full_transcript_of_the_selected_conversation(self) -> None:
        self.keys("j")
        self.app._sync()
        self.assertEqual(self.calls, [("a", False)])

    def test_pane_snapshots_follow_the_same_rules(self) -> None:
        patches = [
            mock.patch.object(app_mod, "load_conversations", return_value=[conv("a", "/w/one")]),
            mock.patch.object(app_mod, "discover_workspaces", return_value=[ALL_WORKSPACES, "/w/one"]),
            mock.patch.object(app_mod, "load_quota", return_value=None),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        app_mod.build_pane_snapshot("left")
        self.assertEqual(self.calls, [])
        with mock.patch.object(app_mod, "read_active_state", return_value=ActiveState(conversation_id="a")):
            app_mod.build_pane_snapshot("right")
        self.assertEqual(self.calls, [("a", True)])


class TranscriptCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.brain = Path(self._tmp.name) / "brain"
        self.calls: list[tuple[str, bool]] = []
        patches = [
            mock.patch.object(AgyProvider, "brain_dir", self.brain),  # transcript stamps are read through the provider now
            mock.patch.object(app_mod, "load_transcript", side_effect=fake_transcript(self.calls)),
            mock.patch.object(app_mod, "reload_state", lambda state, provider=None: None),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.app = App(interval=15.0, fd=slave)
        self.app._saved_attrs = None

    def write_transcript(self, conv_id: str, body: str) -> None:
        log = self.brain / conv_id / ".system_generated" / "logs"
        log.mkdir(parents=True, exist_ok=True)
        (log / "transcript.jsonl").write_text(body, encoding="utf-8")

    def test_unchanged_transcript_file_survives_a_refresh(self) -> None:
        self.write_transcript("a", "one\n")
        first = self.app._transcript("a")
        self.app.refresh_data()
        self.assertIs(self.app._transcript("a"), first)
        self.assertEqual(self.calls, [("a", False)])

    def test_a_changed_transcript_file_is_read_again(self) -> None:
        self.write_transcript("a", "one\n")
        self.app._transcript("a")
        self.write_transcript("a", "one\ntwo, now longer\n")  # the size changes even if the clock does not
        self.app._transcript("a")
        self.assertEqual(len(self.calls), 2)

    def test_without_a_transcript_file_a_refresh_forces_a_reload(self) -> None:
        self.app._transcript("a")
        self.app._transcript("a")
        self.assertEqual(len(self.calls), 1)
        self.app.refresh_data()
        self.app._transcript("a")
        self.assertEqual(len(self.calls), 2)

    def test_full_and_stats_only_loads_are_cached_separately(self) -> None:
        self.write_transcript("a", "one\n")
        self.app._transcript("a")
        self.app._transcript("a", stats_only=True)
        self.app._transcript("a")
        self.app._transcript("a", stats_only=True)
        self.assertEqual(self.calls, [("a", False), ("a", True)])

    def test_the_cache_is_capped_and_drops_the_oldest_entry(self) -> None:
        for index in range(app_mod.TRANSCRIPT_CACHE_SIZE + 6):
            self.app._transcript(f"c{index}")
        self.assertEqual(len(self.app._cache), app_mod.TRANSCRIPT_CACHE_SIZE)
        self.assertNotIn(("agy", "c0", False, False), self.app._cache)  # the cache key is (provider, conversation, stats_only, full)
        self.assertIn(("agy", f"c{app_mod.TRANSCRIPT_CACHE_SIZE + 5}", False, False), self.app._cache)


class FrameAndWakeTests(unittest.TestCase):
    def setUp(self) -> None:
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.app = App(interval=15.0, fd=slave)
        self.app._saved_attrs = None
        self.app.state = ViewState(workspaces=[ALL_WORKSPACES])
        size = mock.patch.object(App, "_size", return_value=(40, 10))
        size.start()
        self.addCleanup(size.stop)
        self.out = io.StringIO()
        stdout = mock.patch("sys.stdout", self.out)
        stdout.start()
        self.addCleanup(stdout.stop)

    def test_an_unchanged_frame_is_not_written_again(self) -> None:
        self.app._draw()
        first = self.out.getvalue()
        self.assertTrue(first)
        self.app._draw()
        self.assertEqual(self.out.getvalue(), first)

    def test_a_resize_redraws_even_an_identical_frame(self) -> None:
        self.app._draw()
        before = len(self.out.getvalue())
        self.app._resized = True
        self.app._draw()
        self.assertIn("\x1b[2J", self.out.getvalue()[before:])

    def test_entering_the_screen_forces_the_next_frame_to_be_drawn(self) -> None:
        self.app._draw()
        self.app._enter_screen()
        before = len(self.out.getvalue())
        self.app._draw()
        self.assertTrue(self.out.getvalue()[before:])

    def test_a_wake_byte_is_drained_without_reading_the_terminal(self) -> None:
        wake_r, wake_w = os.pipe()
        self.addCleanup(os.close, wake_r)
        self.addCleanup(os.close, wake_w)
        os.set_blocking(wake_r, False)
        self.app._wake_r = wake_r
        self.app.state.conversations = []
        os.write(wake_w, b"x")
        with mock.patch.object(App, "refresh_data"), \
                mock.patch.object(App, "_read_input") as read_input, \
                mock.patch.object(App, "_draw", side_effect=lambda: setattr(self.app, "_running", False)):
            self.app._loop()
        read_input.assert_not_called()
        with self.assertRaises(BlockingIOError):
            os.read(wake_r, 1)

    def test_run_installs_a_wakeup_pipe_and_restores_the_previous_one(self) -> None:
        original = signal.set_wakeup_fd(-1)
        seen: dict = {}

        def loop(app: App) -> None:
            seen["fd"] = signal.set_wakeup_fd(-1)  # the pipe is installed while the loop runs
            signal.set_wakeup_fd(seen["fd"])
            seen["wake_r"] = app._wake_r

        try:
            with mock.patch.object(App, "_loop", loop), mock.patch.object(App, "_enter_screen"), \
                    mock.patch.object(App, "_leave_screen"), mock.patch.object(App, "refresh_data"):
                self.app.run()
            self.assertNotEqual(seen["fd"], original)
            self.assertEqual(signal.set_wakeup_fd(-1), original)
            with self.assertRaises(OSError):
                os.fstat(seen["wake_r"])  # the pipe was closed
        finally:
            signal.set_wakeup_fd(original)


class PendingConversationTests(unittest.TestCase):
    """A Right pane waiting for a new conversation re-reads the database at most every two seconds."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = Path(self._tmp.name) / "active.json"
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.app = App(interval=15.0, fd=slave, mode="right", state_path=self.state_path)
        self.load = mock.patch.object(app_mod, "load_conversations", return_value=[])
        self.load_mock = self.load.start()
        self.addCleanup(self.load.stop)

    def test_reads_are_throttled_to_one_every_two_seconds(self) -> None:
        self.app._sync_pinned(100.0)  # the first check reads at once
        self.app._sync_pinned(100.5)
        self.app._sync_pinned(101.9)
        self.assertEqual(self.load_mock.call_count, 1)
        self.app._sync_pinned(102.0)
        self.assertEqual(self.load_mock.call_count, 2)

    def test_a_state_file_change_is_checked_at_once(self) -> None:
        self.app._sync_pinned(100.0)
        write_active_state(ActiveState(conversation_id=None, launched_at=now_iso()), self.state_path)
        self.app._sync_pinned(100.5)
        self.assertEqual(self.load_mock.call_count, 2)
        self.app._sync_pinned(100.6)
        self.assertEqual(self.load_mock.call_count, 2)


class FocusFollowTests(AppHarness):
    """The real refresh_data(), with the conversation list faked so each test can reorder it between refreshes."""

    def setUp(self) -> None:
        super().setUp()
        self.refresh_patch.stop()  # AppHarness mocks refresh_data; these tests need the real one
        self.listing = list(self.app.state.conversations)
        for patch in (
            mock.patch.object(app_mod, "load_conversations", side_effect=lambda **kwargs: list(self.listing)),
            mock.patch.object(app_mod, "load_quota", return_value=None),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def relist(self, *convs: ConversationSummary) -> None:
        self.listing = list(convs)

    def press(self, *keys: str) -> None:
        """Press keys with the agent CLI and the screen switch stubbed out, so Enter and n can launch."""
        with mock.patch.object(app_mod.subprocess, "run"), \
                mock.patch.object(App, "_leave_screen"), mock.patch.object(App, "_enter_screen"):
            self.keys(*keys)

    def focused_id(self) -> str | None:
        item = selected_item(self.app.state)
        return None if item is None else item.conversation_id

    def use_sidebar(self) -> Path:
        """Run as the tmux Left pane: switches go to a mock bridge; the current conversation comes from a state file."""
        self.app.mode = "left"
        self.app.bridge = mock.Mock()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app.state_path = Path(tmp.name) / "active.json"
        return self.app.state_path

    def test_the_sidebar_highlights_the_centre_conversation_apart_from_the_focus(self) -> None:
        write_active_state(ActiveState(conversation_id="c"), self.use_sidebar())
        self.keys("j")  # focus "a" while "c" is open in the centre
        self.app._sync()
        self.assertEqual((self.focused_id(), self.app.state.current_id), ("a", "c"))
        rows = ui_mod._left_panel(self.app.state, 40, 20, self.app.state.now)
        accent = self.app.state.labels.accent_sgr
        marked = [segs[1][0] for segs, _ in rows if len(segs) > 1 and segs[1][1] == f"1;{accent}"]
        self.assertEqual(marked, [selected.title for selected in self.listing if selected.conversation_id == "c"])

    def test_focus_on_the_current_conversation_follows_it_up_the_list(self) -> None:
        self.press("j", "j", "j", "\r")  # open "c", the third row, which makes it the current conversation
        self.app.state.transcript_scroll = 4
        self.relist(conv("c", "/w/one"), conv("a", "/w/one"), conv("b", "/w/two"))
        self.app.refresh_data()
        self.assertEqual((self.focused_id(), self.app.state.selected), ("c", 1))
        self.assertEqual(self.app.state.transcript_scroll, 4)  # still the same conversation, so the scroll stays

    def test_focus_on_another_conversation_stays_on_it_when_the_current_one_moves_up(self) -> None:
        self.press("j", "j", "j", "\r", "k", "k")  # "c" is current; the focus rests on "a"
        self.relist(conv("c", "/w/one"), conv("a", "/w/one"), conv("b", "/w/two"))
        self.app.refresh_data()
        self.assertEqual((self.focused_id(), self.app.state.selected), ("a", 2))

    def test_a_focused_conversation_that_vanishes_is_clamped_without_error(self) -> None:
        self.keys("j", "j", "j")  # focus "c", the last row
        self.relist(conv("a", "/w/one"), conv("b", "/w/two"))
        self.app.refresh_data()
        clamp_selection(self.app.state)  # what _sync() does on every pass
        self.assertEqual((self.focused_id(), self.app.state.selected), ("b", 2))

    def test_a_new_session_started_from_new_takes_the_focus_once_it_is_listed(self) -> None:
        self.app.provider = SessionFake()  # claude-like: the session's id is known when it starts
        self.press("\r")  # Enter on the New row
        started = self.app._current
        self.app.state.transcript_scroll = 3
        self.app.refresh_data()
        self.assertEqual(self.app.state.selected, 0)  # not listed yet, so the focus stays on New
        self.relist(conv(started, "/w/one"), *self.listing)
        self.app.refresh_data()
        self.assertEqual((self.focused_id(), self.app.state.selected), (started, 1))
        self.assertEqual(self.app.state.transcript_scroll, 0)  # another conversation now, so the scroll resets

    def test_a_new_session_does_not_take_the_focus_once_the_user_has_moved_off_new(self) -> None:
        self.app.provider = SessionFake()
        self.press("\r", "j")  # start the session, then move the focus to "a" before it is listed
        started = self.app._current
        self.relist(conv(started, "/w/one"), *self.listing)
        self.app.refresh_data()
        self.assertEqual((self.focused_id(), self.app.state.selected), ("a", 2))

    def test_a_new_session_outside_the_workspace_filter_does_not_take_the_focus(self) -> None:
        self.app.provider = SessionFake()
        self.press("p", "\r")  # filter to /w/one, then start a session there
        started = self.app._current
        self.relist(conv(started, "/w/two"), *self.listing)
        self.app.refresh_data()
        self.assertEqual((self.app.state.workspace, self.app.state.selected), ("/w/one", 0))

    def test_standalone_agy_names_its_new_conversation_once_the_list_shows_it(self) -> None:
        self.press("\r")  # agy gives no id at launch, so there is no current conversation yet
        self.assertIsNone(self.app._current)
        self.relist(conv("fresh", "/w/one", last_modified_time=datetime.now(timezone.utc)), *self.listing)
        self.app.refresh_data()
        self.assertEqual((self.focused_id(), self.app.state.selected), ("fresh", 1))

    def test_the_sidebar_follows_the_current_conversation_named_in_the_state_file(self) -> None:
        path = self.use_sidebar()
        write_active_state(ActiveState(conversation_id="c", workspace_path="/w/one"), path)
        self.keys("j", "j", "j")
        self.relist(conv("c", "/w/one"), conv("a", "/w/one"), conv("b", "/w/two"))
        self.app.refresh_data()
        self.assertEqual((self.focused_id(), self.app.state.selected), ("c", 1))

    def test_the_sidebar_waits_on_new_until_the_state_file_names_the_agy_session(self) -> None:
        path = self.use_sidebar()
        self.keys("\r")  # the bridge starts the session; agy's id is still unknown
        self.app.refresh_data()
        self.assertEqual(self.app.state.selected, 0)
        # The Right pane names the session once agy has written it.
        write_active_state(ActiveState(conversation_id="fresh", workspace_path="/w/one"), path)
        self.relist(conv("fresh", "/w/one"), *self.listing)
        self.app.refresh_data()
        self.assertEqual((self.focused_id(), self.app.state.selected), ("fresh", 1))


class LiveRefreshTests(AppHarness):
    """A changed run-marker stamp refreshes the list, but no sooner than LIVE_REFRESH_GAP after the last refresh."""

    def setUp(self) -> None:
        super().setUp()
        self.stamp: object | None = "before"
        self.app.provider = mock.Mock(live_stamp=lambda: self.stamp)

    def test_run_primes_the_stamp_before_the_first_refresh(self) -> None:
        seen: dict = {}
        with mock.patch.object(App, "_loop", lambda app: seen.update(stamp=app._live_stamp)), \
                mock.patch.object(App, "_enter_screen"), mock.patch.object(App, "_leave_screen"):
            self.app.run()
        self.assertEqual(seen["stamp"], "before")

    def test_a_changed_stamp_inside_the_gap_is_retried_on_a_later_pass(self) -> None:
        self.app._live_stamp = "before"
        self.stamp = "after"
        self.app._last_refresh = time.monotonic() - app_mod.LIVE_REFRESH_GAP / 2
        self.app._poll_live()
        self.app.refresh_data.assert_not_called()
        self.assertEqual(self.app._live_stamp, "before")  # not stored, so the next pass checks again
        self.app._last_refresh = time.monotonic() - app_mod.LIVE_REFRESH_GAP - 0.5
        self.app._poll_live()
        self.app.refresh_data.assert_called_once_with()
        self.assertEqual(self.app._live_stamp, "after")
        self.app._poll_live()  # the same stamp again: nothing to do
        self.app.refresh_data.assert_called_once_with()

    def test_an_unchanged_or_missing_stamp_does_not_refresh(self) -> None:
        self.app._live_stamp = "before"
        self.app._last_refresh = time.monotonic() - 10
        self.app._poll_live()
        self.stamp = None  # a provider with no run markers reports no stamp
        self.app._poll_live()
        self.app.refresh_data.assert_not_called()


class PaneCtrlCTests(AppHarness):
    """In a tmux pane Ctrl+C detaches the client and the pane keeps running; standalone it still quits."""

    def test_ctrl_c_in_each_desk_pane_detaches_and_keeps_running(self) -> None:
        for mode in ("left", "right", "center"):
            with self.subTest(mode=mode), mock.patch.object(App, "_detach_client") as detach:
                self.app.mode = mode
                self.keys("\x03")
                detach.assert_called_once_with()
                self.assertTrue(self.app._running)

    def test_detach_names_the_pane_the_app_runs_in(self) -> None:
        self.app.mode = "left"
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%7"}), mock.patch.object(app_mod, "detach_pane_client") as detach:
            self.app._detach_client()
        self.assertEqual(detach.call_args.args[1], "%7")

    def test_sigint_in_a_pane_detaches_and_the_standalone_one_quits(self) -> None:
        self.app.mode = "left"
        previous = self.app._install_signals()
        try:
            self.assertEqual(signal.getsignal(signal.SIGINT), self.app._on_interrupt)
            with mock.patch.object(App, "_detach_client") as detach:
                self.app._on_interrupt(signal.SIGINT, None)
            detach.assert_called_once_with()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        self.app.mode = "standalone"
        previous = self.app._install_signals()
        try:
            self.assertEqual(signal.getsignal(signal.SIGINT), self.app._on_terminate)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


if __name__ == "__main__":
    unittest.main()
