"""Unit tests for the pure-Python touch controller and config helpers in cli_agent_desk.gtk_host."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import gtk_host as gh  # noqa: E402


class CoordinateAndSgrTests(unittest.TestCase):
    def test_pixel_to_cell_clamps_and_accounts_for_padding(self) -> None:
        self.assertEqual(gh.pixel_to_cell(0, 0, 10, 20, 80, 24), (1, 1))
        self.assertEqual(gh.pixel_to_cell(25, 45, 10, 20, 80, 24), (3, 3))
        self.assertEqual(gh.pixel_to_cell(35, 65, 10, 20, 80, 24, pad_left=10, pad_top=20), (3, 3))
        self.assertEqual(gh.pixel_to_cell(5000, 5000, 10, 20, 80, 24), (80, 24))
        self.assertEqual(gh.pixel_to_cell(-50, -50, 10, 20, 80, 24), (1, 1))
        self.assertEqual(gh.pixel_to_cell(5, 5, 0, 0, 80, 24), (6, 6))

    def test_sgr_sequences_match_1006_format(self) -> None:
        self.assertEqual(gh.sgr_wheel(True, 12, 8), b"\x1b[<64;12;8M")
        self.assertEqual(gh.sgr_wheel(False, 12, 8), b"\x1b[<65;12;8M")
        self.assertEqual(gh.sgr_click(4, 9), b"\x1b[<0;4;9M\x1b[<0;4;9m")
        self.assertEqual(gh.sgr_drag_start(2, 3), b"\x1b[<0;2;3M")
        self.assertEqual(gh.sgr_drag_move(5, 3), b"\x1b[<32;5;3M")
        self.assertEqual(gh.sgr_drag_end(5, 3), b"\x1b[<0;5;3m")


class TouchScrollControllerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ctrl = gh.TouchScrollController()
        self.cw = 10.0
        self.ch = 20.0
        self.cols = 120
        self.rows = 35

    def test_short_tap_emits_left_click_without_wheel_events(self) -> None:
        self.assertEqual(self.ctrl.on_begin("s1", 105.0, 65.0, 1.0), [])
        self.assertEqual(
            self.ctrl.on_update("s1", 107.0, 68.0, 1.02, self.cw, self.ch, self.cols, self.rows),
            [],
        )
        chunks, inertia = self.ctrl.on_end("s1", 107.0, 68.0, 1.05, self.cw, self.ch, self.cols, self.rows)
        self.assertEqual(chunks, [b"\x1b[<0;11;4M\x1b[<0;11;4m"])
        self.assertFalse(inertia)

    def test_vertical_slide_emits_natural_wheel_reports_at_start_cell(self) -> None:
        # Step size is max(12, 20 * 1.8) = 36 px.
        self.ctrl.on_begin("s1", 405.0, 205.0, 1.0)
        # Move finger DOWN 40px -> natural scroll UP (64) at start cell (41, 11).
        down_chunks = self.ctrl.on_update("s1", 405.0, 245.0, 1.05, self.cw, self.ch, self.cols, self.rows)
        self.assertEqual(down_chunks, [b"\x1b[<64;41;11M"])
        # Move finger UP 76px (accum = +4 - 76 = -72px) -> two scroll DOWN (65) steps.
        up_chunks = self.ctrl.on_update("s1", 405.0, 169.0, 1.15, self.cw, self.ch, self.cols, self.rows)
        self.assertEqual(up_chunks, [b"\x1b[<65;41;11M", b"\x1b[<65;41;11M"])

    def test_horizontal_slide_emits_sgr_drag_and_cancel_releases(self) -> None:
        self.ctrl.on_begin("s1", 105.0, 105.0, 1.0)
        start = self.ctrl.on_update("s1", 125.0, 105.0, 1.05, self.cw, self.ch, self.cols, self.rows)
        self.assertEqual(start, [b"\x1b[<0;11;6M", b"\x1b[<32;13;6M"])
        move = self.ctrl.on_update("s1", 155.0, 105.0, 1.10, self.cw, self.ch, self.cols, self.rows)
        self.assertEqual(move, [b"\x1b[<32;16;6M"])
        end, inertia = self.ctrl.on_end("s1", 155.0, 105.0, 1.12, self.cw, self.ch, self.cols, self.rows)
        self.assertEqual(end, [b"\x1b[<0;16;6m"])
        self.assertFalse(inertia)

        self.ctrl.on_begin("s2", 105.0, 105.0, 2.0)
        self.ctrl.on_update("s2", 125.0, 105.0, 2.05, self.cw, self.ch, self.cols, self.rows)
        self.assertEqual(self.ctrl.on_cancel("s2"), [b"\x1b[<0;13;6m"])

    def test_secondary_touch_sequence_is_ignored(self) -> None:
        self.ctrl.on_begin("s1", 50.0, 50.0, 1.0)
        self.assertEqual(self.ctrl.on_begin("s2", 200.0, 200.0, 1.01), [])
        self.assertEqual(
            self.ctrl.on_update("s2", 200.0, 300.0, 1.05, self.cw, self.ch, self.cols, self.rows),
            [],
        )
        self.assertEqual(
            self.ctrl.on_end("s2", 200.0, 300.0, 1.06, self.cw, self.ch, self.cols, self.rows),
            ([], False),
        )

    def test_fast_flick_starts_inertia_and_new_touch_stops_it(self) -> None:
        self.ctrl.on_begin("s1", 200.0, 100.0, 1.0)
        self.ctrl.on_update("s1", 200.0, 160.0, 1.02, self.cw, self.ch, self.cols, self.rows)
        chunks, start_inertia = self.ctrl.on_end("s1", 200.0, 160.0, 1.03, self.cw, self.ch, self.cols, self.rows)
        self.assertEqual(chunks, [])
        self.assertTrue(start_inertia)

        ticks = 0
        emitted: list[bytes] = []
        keep = True
        while keep and ticks < 100:
            step_chunks, keep = self.ctrl.tick_inertia(0.016, self.ch)
            emitted.extend(step_chunks)
            ticks += 1
        self.assertFalse(keep)
        self.assertGreater(len(emitted), 0)
        self.assertTrue(all(chunk.startswith(b"\x1b[<64;") for chunk in emitted))

        # A paused finger before lifting must not trigger inertia.
        self.ctrl.on_begin("s2", 200.0, 100.0, 5.0)
        self.ctrl.on_update("s2", 200.0, 150.0, 5.02, self.cw, self.ch, self.cols, self.rows)
        _, stale_inertia = self.ctrl.on_end("s2", 200.0, 150.0, 5.30, self.cw, self.ch, self.cols, self.rows)
        self.assertFalse(stale_inertia)

        # A new touch immediately cancels running inertia.
        self.ctrl.velocity_y = 1000.0
        self.ctrl.on_begin("s3", 10.0, 10.0, 6.0)
        self.assertEqual(self.ctrl.velocity_y, 0.0)

    def test_stale_active_touch_recovers_after_timeout(self) -> None:
        self.ctrl.on_begin("s1", 50.0, 50.0, 1.0)
        # Missing TOUCH_END for >1.5s should not deadlock subsequent touches.
        self.ctrl.on_begin("s2", 100.0, 100.0, 3.0)
        self.assertEqual(self.ctrl.active_seq, "s2")
        self.assertEqual(self.ctrl.mode, "pending")


class TouchSequenceKeyTests(unittest.TestCase):
    def test_extracts_stable_c_pointer_across_python_wrappers(self) -> None:
        class FakeSeq:
            def __init__(self, text: str) -> None:
                self._text = text

            def __repr__(self) -> str:
                return self._text

        a = FakeSeq("<Gdk.EventSequence object at 0x1111 (GdkEventSequence at 0x1)>")
        b = FakeSeq("<Gdk.EventSequence object at 0x2222 (GdkEventSequence at 0x1)>")
        c = FakeSeq("<Gdk.EventSequence object at 0x3333 (GdkEventSequence at 0x2)>")
        self.assertEqual(gh.touch_sequence_key(a), "0x1")
        self.assertEqual(gh.touch_sequence_key(a), gh.touch_sequence_key(b))
        self.assertNotEqual(gh.touch_sequence_key(a), gh.touch_sequence_key(c))
        self.assertEqual(gh.touch_sequence_key(None), 0)


class TerminalRcTests(unittest.TestCase):
    def test_reads_font_name_and_handles_missing_or_blank(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc = Path(tmp) / "terminalrc"
            self.assertIsNone(gh.read_terminalrc_font(rc))
            rc.write_text("[Configuration]\n# comment\nFontName=D2Coding 13\nFontUseSystem=FALSE\n", encoding="utf-8")
            self.assertEqual(gh.read_terminalrc_font(rc), "D2Coding 13")
            rc.write_text("[Configuration]\nFontName=   \n", encoding="utf-8")
            self.assertIsNone(gh.read_terminalrc_font(rc))


class ChildEnvTests(unittest.TestCase):
    def test_sets_xterm_term_even_when_parent_has_dumb_term(self) -> None:
        with mock.patch.dict(os.environ, {"TERM": "dumb", "TMUX": "/tmp/tmux-1,2,3"}, clear=True):
            env = dict(item.split("=", 1) for item in gh._child_env("#ffffff"))
        self.assertEqual(env["TERM"], "xterm-256color")
        self.assertEqual(env["COLORTERM"], "truecolor")
        self.assertEqual(env["COLORFGBG"], "0;15")
        self.assertNotIn("TMUX", env)


class VteSpawnSmokeTests(unittest.TestCase):
    def test_vte_spawn_async_helper_spawns_child(self) -> None:
        try:
            import gi
            gi.require_version("Gtk", "3.0")
            gi.require_version("Vte", "2.91")
            from gi.repository import GLib, Gtk, Vte
        except (ImportError, ValueError):
            self.skipTest("PyGObject Gtk 3.0 + Vte 2.91 not available")
        ok, _ = Gtk.init_check([])
        if not ok:
            self.skipTest("no X11/Wayland display available")

        term = Vte.Terminal()
        results: list[tuple[int, object]] = []

        def on_spawn(_term: object, pid: int, err: object, *_rest: object) -> None:
            results.append((pid, err))
            Gtk.main_quit()

        gh._spawn_terminal(term, os.getcwd(), [sys.executable, "-c", "pass"], None, on_spawn, Vte, GLib)
        timer = GLib.timeout_add(2000, Gtk.main_quit)
        try:
            Gtk.main()
        finally:
            GLib.source_remove(timer)

        self.assertEqual(len(results), 1)
        pid, err = results[0]
        self.assertIsNone(err)
        self.assertGreater(pid, 0)


if __name__ == "__main__":
    unittest.main()
