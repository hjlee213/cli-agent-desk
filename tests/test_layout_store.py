"""Persisted pane widths: the layout file, saved-width clamping, tmux persistence and App behaviour."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.app import App  # noqa: E402
from cli_agent_desk.layout_store import (  # noqa: E402
    DEFAULT_LAYOUT_PATH,
    SavedLayout,
    clear_layout,
    read_layout,
    write_layout,
)
from test_resize import FakeTmux as ResizeFake  # noqa: E402
from test_toggle import FakeTmuxServer  # noqa: E402


class PaneFake(FakeTmuxServer):
    """FakeTmuxServer that also understands ``resize-pane -L/-R`` as the pane keys send them."""

    def _dispatch(self, command: list[str]) -> str:
        if command[0] == "resize-pane" and ("-L" in command or "-R" in command):
            pane = command[command.index("-t") + 1]
            delta = 3 if "-R" in command else -3
            window = self.panes[pane]["window"]
            widest = max((pid for pid in self.window_panes(window) if pid != pane),
                         key=lambda pid: self.panes[pid]["width"])
            self.panes[pane]["width"] += delta
            self.panes[widest]["width"] -= delta
            return ""
        return super()._dispatch(command)


class LayoutFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "desk-agy" / "layout.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_default_path_lives_under_the_cache_directory(self) -> None:
        self.assertEqual(DEFAULT_LAYOUT_PATH.name, "layout.json")
        self.assertEqual(DEFAULT_LAYOUT_PATH.parent.name, "agy")

    def test_missing_file_reads_as_no_saved_layout(self) -> None:
        self.assertEqual(read_layout(self.path), SavedLayout())

    def test_corrupt_or_wrong_shape_files_read_as_defaults(self) -> None:
        self.path.parent.mkdir(parents=True)
        for body in ["{broken", "[1, 2]", "\"text\"", "null", ""]:
            with self.subTest(body=body):
                self.path.write_text(body, encoding="utf-8")
                self.assertEqual(read_layout(self.path), SavedLayout())

    def test_bad_field_types_are_dropped_individually(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({
            "left_width": "31",
            "right_width": -4,
            "left_delta": True,
            "right_delta": "three",
        }), encoding="utf-8")
        self.assertEqual(read_layout(self.path), SavedLayout())
        self.path.write_text(json.dumps({"left_width": 33, "right_width": 0, "left_delta": -6}), encoding="utf-8")
        self.assertEqual(read_layout(self.path), SavedLayout(left_width=33, left_delta=-6))

    def test_keys_left_by_the_removed_composer_are_ignored_and_dropped_on_write(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({
            "left_width": 36, "right_width": 30,
            "composer": "%3", "composer_h": 5, "composer_height": 5,
        }), encoding="utf-8")
        loaded = read_layout(self.path)
        self.assertEqual(loaded, SavedLayout(left_width=36, right_width=30))
        write_layout(loaded, self.path)
        self.assertEqual(set(json.loads(self.path.read_text(encoding="utf-8"))),
                         {"left_width", "right_width", "left_delta", "right_delta", "tool_width"})

    def test_round_trip_keeps_every_field(self) -> None:
        original = SavedLayout(left_width=36, right_width=30, left_delta=3, right_delta=-3, tool_width=44)
        write_layout(original, self.path)
        self.assertEqual(read_layout(self.path), original)

    def test_write_creates_the_directory_and_leaves_no_temp_files(self) -> None:
        write_layout(SavedLayout(left_width=31), self.path)
        write_layout(SavedLayout(left_width=32), self.path)
        self.assertEqual(read_layout(self.path).left_width, 32)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["layout.json"])

    def test_failed_replace_keeps_the_old_file(self) -> None:
        write_layout(SavedLayout(left_width=31), self.path)
        with mock.patch("cli_agent_desk.layout_store.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                write_layout(SavedLayout(left_width=50), self.path)
        self.assertEqual(read_layout(self.path).left_width, 31)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["layout.json"])

    def test_clear_removes_the_file_and_tolerates_a_missing_one(self) -> None:
        write_layout(SavedLayout(left_width=31), self.path)
        clear_layout(self.path)
        self.assertFalse(self.path.exists())
        clear_layout(self.path)  # already gone: no error
        self.assertEqual(read_layout(self.path), SavedLayout())


class SavedWidthTests(unittest.TestCase):
    def test_no_saved_layout_gives_the_defaults(self) -> None:
        self.assertEqual(tl.layout_widths(120), (31, 56, 31))
        self.assertEqual(tl.layout_widths(120, SavedLayout()), (31, 56, 31))

    def test_saved_widths_replace_the_defaults(self) -> None:
        self.assertEqual(tl.layout_widths(120, SavedLayout(left_width=36, right_width=30)), (36, 52, 30))
        self.assertEqual(tl.layout_widths(120, SavedLayout(left_width=40)), (40, 47, 31))

    def test_saved_widths_below_the_minimum_are_raised(self) -> None:
        left, centre, right = tl.layout_widths(120, SavedLayout(left_width=3, right_width=1))
        self.assertEqual((left, right), (tl.SIDE_MIN, tl.SIDE_MIN))
        self.assertEqual(left + centre + right + 2, 120)

    def test_oversized_saved_widths_shrink_to_keep_the_centre(self) -> None:
        left, centre, right = tl.layout_widths(120, SavedLayout(left_width=90, right_width=90))
        self.assertGreaterEqual(centre, tl.CENTER_MIN)
        self.assertEqual(centre, tl.CENTER_MIN)
        self.assertEqual(left + right, 120 - 2 - tl.CENTER_MIN)
        self.assertLessEqual(abs(left - right), 1)  # the wider side gave up columns first

    def test_invariants_hold_across_sizes_and_saved_values(self) -> None:
        saved_values = [None, 1, 24, 31, 50, 500]
        for cols in range(tl.MIN_COLUMNS, 220, 7):
            for left_w in saved_values:
                for right_w in saved_values:
                    with self.subTest(cols=cols, left_w=left_w, right_w=right_w):
                        layout = SavedLayout(left_width=left_w, right_width=right_w)
                        left, centre, right = tl.layout_widths(cols, layout)
                        self.assertGreaterEqual(left, tl.SIDE_MIN)
                        self.assertGreaterEqual(right, tl.SIDE_MIN)
                        self.assertGreaterEqual(centre, tl.CENTER_MIN)
                        self.assertEqual(left + centre + right + 2, cols)

    def test_too_narrow_terminals_are_still_refused(self) -> None:
        with self.assertRaises(ValueError):
            tl.layout_widths(tl.MIN_COLUMNS - 1, SavedLayout(left_width=24))


class SaveTmuxWidthsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "layout.json"
        self.server = PaneFake()
        self.tmux = tl.Tmux(runner=self.server.runner)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_saves_the_widths_of_three_visible_panes(self) -> None:
        self.server.panes["%0"]["width"] = 36
        self.server.panes["%1"]["width"] = 51
        self.assertTrue(tl.save_current_tmux_widths(self.tmux, self.path))
        self.assertEqual(read_layout(self.path), SavedLayout(left_width=36, right_width=31))

    def test_standalone_deltas_are_preserved(self) -> None:
        write_layout(SavedLayout(left_delta=6, right_delta=-3), self.path)
        tl.save_current_tmux_widths(self.tmux, self.path)
        layout = read_layout(self.path)
        self.assertEqual((layout.left_delta, layout.right_delta), (6, -3))
        self.assertEqual((layout.left_width, layout.right_width), (31, 31))

    def test_nothing_is_saved_while_a_side_pane_is_collapsed(self) -> None:
        write_layout(SavedLayout(left_width=40, right_width=35), self.path)
        tl.toggle_pane(self.tmux, "left")
        self.assertFalse(tl.save_current_tmux_widths(self.tmux, self.path))
        self.assertEqual(read_layout(self.path), SavedLayout(left_width=40, right_width=35))

    def test_nothing_is_saved_in_a_terminal_too_narrow_for_three_panes(self) -> None:
        self.server.windows["@0"] = tl.MIN_COLUMNS - 1
        self.assertFalse(tl.save_current_tmux_widths(self.tmux, self.path))
        self.assertFalse(self.path.exists())

    def test_no_layout_path_means_no_tmux_calls_and_no_file(self) -> None:
        self.assertFalse(tl.save_current_tmux_widths(self.tmux, None))
        self.assertEqual(self.server.calls, [])

    def test_missing_workspace_metadata_propagates_as_tmux_error(self) -> None:
        del self.server.options["@agy_win"]
        with self.assertRaises(tl.TmuxError):
            tl.save_current_tmux_widths(self.tmux, self.path)


    def test_default_widths_without_a_saved_file_write_nothing(self) -> None:
        self.assertFalse(tl.save_current_tmux_widths(self.tmux, self.path))  # 31 / 56 / 31 on 120 columns
        self.assertFalse(self.path.exists())


class SessionFake(PaneFake):
    """PaneFake that also answers the session-targeted queries that reset_pane_widths and the drag check make."""

    def _dispatch(self, command: list[str]) -> str:
        name, args = command[0], list(command[1:])
        if name in ("list-panes", "display-message") and "-t" in args:
            index = args.index("-t") + 1
            if args[index] == tl.SESSION_NAME:
                args[index] = "@0"
        if name == "list-panes" and args[-1] == "#{pane_id} #{pane_left}":
            lines, left = [], 0
            for pid in self.window_panes("@0"):
                lines.append(f"{pid} {left}")
                left += self.panes[pid]["width"] + 1
            return "\n".join(lines)
        return super()._dispatch([name, *args])


class EqualsAndOuterResizeTests(unittest.TestCase):
    """`=` must stay a reset, and an outer terminal resize must not be saved as a border drag."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "layout.json"
        self.server = SessionFake()
        self.tmux = tl.Tmux(runner=self.server.runner)
        # The sidebar's pane width is what the App sees as its own size, as in a real pane.
        size = mock.patch.object(App, "_size", lambda app: (self.server.panes["%0"]["width"], 30))
        size.start()
        self.addCleanup(size.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make_app(self) -> App:
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        return App(interval=15.0, fd=slave, mode="left", tmux=self.tmux, layout_path=self.path,
                   state_path=Path(self._tmp.name) / "active.json")

    def test_equals_leaves_the_layout_file_deleted_when_synced_before_and_after(self) -> None:
        self.server.panes["%0"]["width"] = 40
        self.server.panes["%1"]["width"] = 47
        write_layout(SavedLayout(left_width=40, right_width=35), self.path)
        app = self.make_app()
        app._sync()  # before the reset: records the sidebar width
        app._handle_key("=")
        self.assertFalse(self.path.exists())
        self.assertEqual(self.server.widths(), {"%0": 31, "%1": 56, "%2": 31})
        app._sync()  # after the reset: the new width is ours, not a border drag
        self.assertFalse(self.path.exists())

        self.server.panes["%0"]["width"] = 36  # a real drag afterwards is still saved
        self.server.panes["%1"]["width"] = 51
        app._sync()
        self.assertEqual(read_layout(self.path), SavedLayout(left_width=36, right_width=31))

    def test_an_outer_terminal_resize_is_not_saved_as_a_drag(self) -> None:
        app = self.make_app()
        app._sync()  # first look at a 120-column window
        self.server.windows["@0"] = 100  # the outer terminal shrinks and tmux rescales the panes
        self.server.panes["%0"]["width"] = 30
        self.server.panes["%1"]["width"] = 41
        self.server.panes["%2"]["width"] = 27
        app._on_winch(0, None)
        app._sync()
        self.assertFalse(self.path.exists())

        self.server.panes["%0"]["width"] = 36  # now a border drag in the smaller window
        self.server.panes["%1"]["width"] = 35
        app._sync()
        self.assertEqual(read_layout(self.path), SavedLayout(left_width=36, right_width=27))

    def test_saved_widths_are_reapplied_when_window_grew_before_first_sync(self) -> None:
        write_layout(SavedLayout(left_width=41, right_width=34), self.path)
        self.server.options["@agy_win_w"] = "80"  # session was created at 80 cols, then maximized to 180
        self.server.windows["@0"] = 180
        self.server.panes["%0"]["width"] = 65
        self.server.panes["%1"]["width"] = 48
        self.server.panes["%2"]["width"] = 65
        app = self.make_app()
        app._sync()
        self.assertEqual(self.server.widths(), {"%0": 41, "%1": 103, "%2": 34})
        self.assertEqual(self.server.options["@agy_win_w"], "180")
        self.assertEqual(self.server.options["@agy_left_w"], "41")
        self.assertEqual(self.server.options["@agy_right_w"], "34")
        self.assertEqual(read_layout(self.path), SavedLayout(left_width=41, right_width=34))

    def test_saved_widths_are_reapplied_after_subsequent_outer_resize(self) -> None:
        write_layout(SavedLayout(left_width=41, right_width=34), self.path)
        self.server.options["@agy_win_w"] = "120"
        self.server.panes["%0"]["width"] = 41
        self.server.panes["%1"]["width"] = 43
        self.server.panes["%2"]["width"] = 34
        app = self.make_app()
        app._sync()
        self.server.windows["@0"] = 180
        self.server.panes["%0"]["width"] = 62
        self.server.panes["%1"]["width"] = 65
        self.server.panes["%2"]["width"] = 51
        app._on_winch(0, None)
        app._sync()
        self.assertEqual(self.server.widths(), {"%0": 41, "%1": 103, "%2": 34})
        self.assertEqual(read_layout(self.path), SavedLayout(left_width=41, right_width=34))

    def test_startup_meta_failure_does_not_turn_outer_resize_into_drag_save(self) -> None:
        write_layout(SavedLayout(left_width=41, right_width=34), self.path)
        saved_win = self.server.options.pop("@agy_win")  # simulate _record_workspace not yet finished
        app = self.make_app()
        app._sync()  # fails safely without latching _pane_width / _window_width
        self.server.options["@agy_win"] = saved_win
        self.server.options["@agy_win_w"] = "80"
        self.server.windows["@0"] = 180
        self.server.panes["%0"]["width"] = 65
        self.server.panes["%1"]["width"] = 48
        self.server.panes["%2"]["width"] = 65
        app._sync()
        self.assertEqual(self.server.widths(), {"%0": 41, "%1": 103, "%2": 34})
        self.assertEqual(read_layout(self.path), SavedLayout(left_width=41, right_width=34))


class ResetClearsLayoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "layout.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reset_with_a_layout_path_clears_the_saved_widths(self) -> None:
        write_layout(SavedLayout(left_width=40, right_width=35, left_delta=3), self.path)
        widths = tl.reset_pane_widths(tl.Tmux(runner=ResizeFake()), total_cols=120, layout_path=self.path)
        self.assertEqual(widths, (31, 56, 31))
        self.assertFalse(self.path.exists())

    def test_reset_without_a_layout_path_leaves_the_file_alone(self) -> None:
        write_layout(SavedLayout(left_width=40), self.path)
        tl.reset_pane_widths(tl.Tmux(runner=ResizeFake()), total_cols=120)
        self.assertEqual(read_layout(self.path).left_width, 40)


class StandalonePersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "layout.json"
        size = mock.patch.object(App, "_size", return_value=(120, 35))
        size.start()
        self.addCleanup(size.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make_app(self) -> App:
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        return App(interval=15.0, fd=slave, layout_path=self.path)

    def test_adjustments_survive_a_restart(self) -> None:
        first = self.make_app()
        first._handle_key("]")
        first._handle_key("]")
        self.assertEqual(read_layout(self.path).left_delta, 6)

        restarted = self.make_app()
        self.assertEqual(restarted.state.left_delta, 6)
        self.assertEqual(restarted.state.right_delta, 0)

    def test_right_focus_persists_the_right_delta(self) -> None:
        app = self.make_app()
        app._handle_key("\t")
        app._handle_key("\t")
        app._handle_key("]")
        self.assertEqual((read_layout(self.path).left_delta, read_layout(self.path).right_delta), (0, 3))

    def test_equals_resets_and_clears_the_file(self) -> None:
        app = self.make_app()
        app._handle_key("]")
        app._handle_key("=")
        self.assertFalse(self.path.exists())
        restarted = self.make_app()
        self.assertEqual((restarted.state.left_delta, restarted.state.right_delta), (0, 0))

    def test_saved_tmux_widths_are_kept_when_deltas_change(self) -> None:
        write_layout(SavedLayout(left_width=36, right_width=30), self.path)
        app = self.make_app()
        app._handle_key("]")
        layout = read_layout(self.path)
        self.assertEqual((layout.left_width, layout.right_width, layout.left_delta), (36, 30, 3))

    def test_without_a_layout_path_nothing_is_written(self) -> None:
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        app = App(interval=15.0, fd=slave)
        app._handle_key("]")
        app._handle_key("=")
        self.assertEqual(list(Path(self._tmp.name).iterdir()), [])

    def test_a_stored_layout_is_loaded_into_a_standalone_app_only(self) -> None:
        write_layout(SavedLayout(left_delta=9, right_delta=-6), self.path)
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        panel = App(interval=15.0, fd=slave, mode="left", layout_path=self.path)
        self.assertEqual(panel.state.left_delta, 0)
        standalone = App(interval=15.0, fd=slave, layout_path=self.path)
        self.assertEqual((standalone.state.left_delta, standalone.state.right_delta), (9, -6))


class PanePersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "layout.json"
        self.server = PaneFake()
        self.tmux = tl.Tmux(runner=self.server.runner)
        self.size = [(31, 30)]
        patcher = mock.patch.object(App, "_size", lambda app: self.size[0])
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make_app(self, mode: str) -> App:
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        app = App(interval=15.0, fd=slave, mode=mode, tmux=self.tmux, layout_path=self.path,
                  state_path=Path(self._tmp.name) / "active.json")  # never touch the real active state
        return app

    def test_resize_key_in_the_sidebar_saves_the_new_widths(self) -> None:
        app = self.make_app("left")
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%0"}):
            app._handle_key("]")
        self.assertEqual(self.server.panes["%0"]["width"], 34)
        self.assertEqual(read_layout(self.path), SavedLayout(left_width=34, right_width=31))

    def test_equals_in_a_pane_clears_the_saved_layout(self) -> None:
        write_layout(SavedLayout(left_width=40, right_width=35), self.path)
        app = self.make_app("left")
        with mock.patch.object(app_mod, "reset_pane_widths", return_value=(31, 56, 31)) as reset:
            app._handle_key("=")
        reset.assert_called_once()
        self.assertIs(reset.call_args.kwargs["layout_path"], self.path)

    def test_a_border_drag_is_saved_but_the_first_observation_is_not(self) -> None:
        app = self.make_app("left")
        app._sync()
        self.assertFalse(self.path.exists())  # first draw never writes

        self.server.panes["%0"]["width"] = 36  # the user drags the sidebar border
        self.server.panes["%1"]["width"] -= 5
        self.size[0] = (36, 30)
        app._sync()
        self.assertEqual(read_layout(self.path), SavedLayout(left_width=36, right_width=31))

    def test_no_save_when_nothing_changed(self) -> None:
        app = self.make_app("right")
        app._sync()
        app._sync()
        self.assertFalse(self.path.exists())

    def test_drag_while_a_side_is_collapsed_is_not_saved(self) -> None:
        tl.toggle_pane(self.tmux, "right")
        app = self.make_app("left")
        app._sync()
        self.size[0] = (36, 30)
        app._sync()
        self.assertFalse(self.path.exists())

    def test_missing_tmux_never_crashes_the_pane(self) -> None:
        def boom(argv):
            raise FileNotFoundError("tmux")

        app = self.make_app("left")
        app._tmux = tl.Tmux(runner=boom)
        app._sync()
        self.size[0] = (36, 30)
        app._sync()  # swallowed: the drag cannot be saved, but the pane keeps running
        self.assertFalse(self.path.exists())


class LaunchCliTests(unittest.TestCase):
    def test_layout_file_defaults_to_the_cache_location_and_can_be_set(self) -> None:
        from cli_agent_desk.__main__ import build_parser

        self.assertEqual(build_parser().parse_args([]).layout_file, DEFAULT_LAYOUT_PATH)
        self.assertEqual(build_parser().parse_args(["--layout-file", "/x/l.json"]).layout_file, Path("/x/l.json"))


if __name__ == "__main__":
    unittest.main()
