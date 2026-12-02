"""Tests for key and SGR mouse decoding."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk.app import tokenize_keys  # noqa: E402
from cli_agent_desk.keys import MOUSE_OFF, MOUSE_ON, MouseEvent, incomplete_tail  # noqa: E402


class SgrMouseTests(unittest.TestCase):
    def test_press_and_release_parse_with_one_based_coordinates(self) -> None:
        press, release = tokenize_keys("\x1b[<0;12;7M\x1b[<0;12;7m")
        self.assertEqual(press, MouseEvent(0, 12, 7, True))
        self.assertEqual(release, MouseEvent(0, 12, 7, False))
        self.assertTrue(press.is_left_press)
        self.assertFalse(release.is_left_press)

    def test_wheel_up_and_down(self) -> None:
        up, down = tokenize_keys("\x1b[<64;3;4M\x1b[<65;3;4M")
        self.assertTrue(up.is_wheel_up)
        self.assertFalse(up.is_wheel_down)
        self.assertTrue(down.is_wheel_down)
        self.assertFalse(down.is_left_press)

    def test_modifier_bits_do_not_change_the_button(self) -> None:
        shift_click = MouseEvent(4, 1, 1, True)  # left + shift
        ctrl_wheel = MouseEvent(64 | 16, 1, 1, True)
        self.assertTrue(shift_click.is_left_press)
        self.assertTrue(ctrl_wheel.is_wheel_up)

    def test_right_button_is_not_a_left_press(self) -> None:
        (event,) = tokenize_keys("\x1b[<2;5;5M")
        self.assertFalse(event.is_left_press)
        self.assertEqual(event.button, 2)

    def test_mixed_with_keys_and_arrows(self) -> None:
        keys = tokenize_keys("j\x1b[A\x1b[<0;2;3Mk\x1b[Bq")
        self.assertEqual(keys[0], "j")
        self.assertEqual(keys[1], "up")
        self.assertIsInstance(keys[2], MouseEvent)
        self.assertEqual(keys[3], "k")
        self.assertEqual(keys[4], "down")
        self.assertEqual(keys[5], "q")
        self.assertEqual(len(keys), 6)

    def test_unknown_mouse_like_report_is_not_misread_as_keys(self) -> None:
        keys = tokenize_keys("\x1b[<0;1;1Mx")
        self.assertIsInstance(keys[0], MouseEvent)
        self.assertEqual(keys[1], "x")

    def test_plain_escape_and_korean_still_work(self) -> None:
        self.assertEqual(tokenize_keys("\x1b"), ["esc"])
        self.assertEqual(tokenize_keys("한"), ["한"])

    def test_partial_mouse_report_is_held_back_until_complete(self) -> None:
        text = "ab\x1b[<0;1"
        cut = incomplete_tail(text)
        self.assertEqual(text[:cut], "ab")
        self.assertEqual(text[cut:], "\x1b[<0;1")
        self.assertEqual(incomplete_tail("\x1b[<0;1;1M"), len("\x1b[<0;1;1M"))

    def test_partial_csi_introducer_is_held_but_lone_escape_is_not(self) -> None:
        self.assertEqual(incomplete_tail("x\x1b["), 1)
        self.assertEqual(incomplete_tail("x\x1b"), 2)  # lone ESC is processed immediately
        self.assertEqual(incomplete_tail("plain"), 5)

    def test_mouse_enable_and_disable_sequences(self) -> None:
        self.assertEqual(MOUSE_ON, "\x1b[?1000h\x1b[?1006h")
        self.assertEqual(MOUSE_OFF, "\x1b[?1006l\x1b[?1000l")


if __name__ == "__main__":
    unittest.main()
