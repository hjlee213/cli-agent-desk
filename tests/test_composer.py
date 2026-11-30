"""Composer pane: editing state, CJK wrapping, input tokenizer, rendering, the paste bridge and key handling."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_tui import __main__ as cli  # noqa: E402
from agy_tui import composer as cp  # noqa: E402
from agy_tui import tmux_launcher as tl  # noqa: E402
from agy_tui.keys import MouseEvent  # noqa: E402
from agy_tui.ui import display_width, strip_ansi  # noqa: E402


class ComposerStateTests(unittest.TestCase):
    def test_starts_as_one_empty_line(self) -> None:
        state = cp.ComposerState()
        self.assertEqual(state.lines, [""])
        self.assertEqual(state.text, "")

    def test_typing_inserts_at_the_cursor(self) -> None:
        state = cp.ComposerState()
        state.insert_text("helo")
        state.move_left()
        state.insert_text("l")
        self.assertEqual(state.text, "hello")
        self.assertEqual(state.col, 4)

    def test_insert_text_normalises_line_endings_and_drops_other_controls(self) -> None:
        state = cp.ComposerState()
        state.insert_text("a\r\nb\rc\x1b\x07d\te")
        self.assertEqual(state.lines, ["a", "b", "cde"])

    def test_multiline_paste_places_the_cursor_on_the_last_pasted_line(self) -> None:
        state = cp.ComposerState()
        state.set_text("start end")
        state.col = 6  # between "start " and "end"
        state.insert_text("one\ntwo\nthree")
        self.assertEqual(state.lines, ["start one", "two", "threeend"])
        self.assertEqual((state.row, state.col), (2, 5))

    def test_set_text_puts_the_cursor_at_the_end(self) -> None:
        state = cp.ComposerState()
        state.set_text("alpha\nbeta")
        self.assertEqual(state.lines, ["alpha", "beta"])
        self.assertEqual((state.row, state.col), (1, 4))

    def test_newline_splits_the_line_at_the_cursor(self) -> None:
        state = cp.ComposerState()
        state.set_text("abcd")
        state.col = 2
        state.insert_newline()
        self.assertEqual(state.lines, ["ab", "cd"])
        self.assertEqual((state.row, state.col), (1, 0))

    def test_backspace_at_column_zero_joins_with_the_line_above(self) -> None:
        state = cp.ComposerState()
        state.set_text("ab\ncd")
        state.col = 0
        state.backspace()
        self.assertEqual(state.lines, ["abcd"])
        self.assertEqual((state.row, state.col), (0, 2))

    def test_delete_at_line_end_joins_the_next_line(self) -> None:
        state = cp.ComposerState()
        state.set_text("ab\ncd")
        state.row, state.col = 0, 2
        state.delete()
        self.assertEqual(state.lines, ["abcd"])

    def test_arrows_wrap_across_lines(self) -> None:
        state = cp.ComposerState()
        state.set_text("ab\ncd")
        state.row, state.col = 1, 0
        state.move_left()
        self.assertEqual((state.row, state.col), (0, 2))
        state.move_right()
        self.assertEqual((state.row, state.col), (1, 0))

    def test_home_and_end_stay_on_the_current_line(self) -> None:
        state = cp.ComposerState()
        state.set_text("abc\ndefg")
        state.move_home()
        self.assertEqual(state.col, 0)
        state.move_end()
        self.assertEqual(state.col, 4)

    def test_ctrl_u_clears_before_the_cursor_or_everything_at_column_zero(self) -> None:
        state = cp.ComposerState()
        state.set_text("keep drop")
        state.col = 5
        state.clear_to_start()
        self.assertEqual(state.lines, ["drop"])
        self.assertEqual(state.col, 0)
        state.clear_to_start()  # at column 0: the whole buffer goes
        self.assertEqual(state.lines, [""])

    def test_ctrl_k_clears_from_the_cursor_to_line_end(self) -> None:
        state = cp.ComposerState()
        state.set_text("keep drop")
        state.col = 4
        state.clear_to_end()
        self.assertEqual(state.lines, ["keep"])

    def test_ctrl_w_deletes_the_word_before_the_cursor(self) -> None:
        state = cp.ComposerState()
        state.set_text("one two  three")
        state.delete_word_back()
        self.assertEqual(state.text, "one two  ")
        state.delete_word_back()
        self.assertEqual(state.text, "one ")

    def test_ctrl_c_clears_the_buffer(self) -> None:
        state = cp.ComposerState()
        state.set_text("some\ntext")
        state.clear_all()
        self.assertEqual(state.lines, [""])
        self.assertEqual((state.row, state.col), (0, 0))

    def test_submit_returns_the_text_clears_the_buffer_and_records_history(self) -> None:
        state = cp.ComposerState()
        state.set_text("first")
        self.assertEqual(state.submit(), "first")
        self.assertEqual(state.text, "")
        self.assertEqual(state.history, ["first"])

    def test_submit_of_blank_text_does_nothing(self) -> None:
        state = cp.ComposerState()
        state.set_text("   ")
        self.assertIsNone(state.submit())
        self.assertEqual(state.text, "   ")
        self.assertEqual(state.history, [])

    def test_consecutive_identical_submissions_are_stored_once(self) -> None:
        state = cp.ComposerState()
        for text in ("same", "same", "other", "same"):
            state.set_text(text)
            state.submit()
        self.assertEqual(state.history, ["same", "other", "same"])

    def test_history_is_capped_at_one_hundred_entries(self) -> None:
        state = cp.ComposerState()
        for n in range(105):
            state.set_text(f"prompt {n}")
            state.submit()
        self.assertEqual(len(state.history), 100)
        self.assertEqual(state.history[0], "prompt 5")

    def test_up_and_down_walk_history_and_restore_the_draft(self) -> None:
        state = cp.ComposerState()
        for text in ("one", "two"):
            state.set_text(text)
            state.submit()
        state.set_text("draft")
        state.move_up()
        self.assertEqual(state.text, "two")
        state.move_up()
        self.assertEqual(state.text, "one")
        state.move_up()  # already at the oldest entry
        self.assertEqual(state.text, "one")
        state.move_down()
        self.assertEqual(state.text, "two")
        state.move_down()
        self.assertEqual(state.text, "draft")
        self.assertIsNone(state.history_index)

    def test_up_inside_a_multiline_buffer_moves_the_cursor_before_history(self) -> None:
        state = cp.ComposerState()
        state.set_text("older")
        state.submit()
        state.set_text("a\nb")
        state.move_up()
        self.assertEqual(state.text, "a\nb")
        self.assertEqual(state.row, 0)

    def test_move_rows_scrolls_the_cursor_without_touching_history(self) -> None:
        state = cp.ComposerState()
        state.set_text("older")
        state.submit()
        state.set_text("a\nb\nc")
        state.move_rows(-5)
        self.assertEqual(state.row, 0)
        self.assertEqual(state.text, "a\nb\nc")
        state.move_rows(10)
        self.assertEqual(state.row, 2)

    def test_notice_is_live_until_it_expires(self) -> None:
        state = cp.ComposerState()
        state.set_notice("Sent ✓", duration=2.0, now=10.0)
        self.assertEqual(state.notice, "Sent ✓")
        self.assertEqual(state.notice_until, 12.0)
        self.assertFalse(state.notice_is_error)


class WrapTests(unittest.TestCase):
    def test_hangul_moves_whole_to_the_next_row_at_a_column_boundary(self) -> None:
        rows, cur_row, cur_col = cp.wrap_composer_lines(["가나다라"], 5, 0, 3)
        self.assertEqual(rows, [(0, "가나"), (0, "다라")])
        self.assertEqual((cur_row, cur_col), (1, 2))

    def test_a_wide_character_is_never_split(self) -> None:
        rows, _cur_row, _cur_col = cp.wrap_composer_lines(["가나"], 3, 0, 0)
        self.assertEqual(rows, [(0, "가"), (0, "나")])

    def test_cursor_at_the_end_of_a_full_row_stays_on_that_row(self) -> None:
        rows, cur_row, cur_col = cp.wrap_composer_lines(["abcd"], 4, 0, 4)
        self.assertEqual(rows, [(0, "abcd")])
        self.assertEqual((cur_row, cur_col), (0, 4))

    def test_cursor_on_a_soft_wrap_boundary_goes_to_the_start_of_the_next_row(self) -> None:
        rows, cur_row, cur_col = cp.wrap_composer_lines(["abcdef"], 3, 0, 3)
        self.assertEqual(rows, [(0, "abc"), (0, "def")])
        self.assertEqual((cur_row, cur_col), (1, 0))

    def test_empty_lines_keep_one_row_each(self) -> None:
        rows, cur_row, cur_col = cp.wrap_composer_lines(["", "x", ""], 10, 2, 0)
        self.assertEqual(rows, [(0, ""), (1, "x"), (2, "")])
        self.assertEqual((cur_row, cur_col), (2, 0))

    def test_a_character_wider_than_the_row_still_gets_a_row(self) -> None:
        rows, _r, _c = cp.wrap_composer_lines(["가"], 1, 0, 0)
        self.assertEqual(rows, [(0, "가")])


class TokenizerTests(unittest.TestCase):
    def test_bracketed_paste_is_one_event_and_keeps_its_newlines(self) -> None:
        tokens = cp.tokenize_composer_input("\x1b[200~one\ntwo\x1b[201~")
        self.assertEqual(tokens, [cp.PasteEvent("one\ntwo")])

    def test_enter_and_newline_variants(self) -> None:
        cases = {
            "\r": "enter",
            "\n": "newline",
            "\x1b\r": "newline",
            "\x1b\n": "newline",
            "\x1b[13;2u": "newline",
            "\x1b[27;2;13~": "newline",
        }
        for raw, name in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(cp.tokenize_composer_input(raw), [name])

    def test_editing_keys(self) -> None:
        cases = {
            "\x7f": "backspace",
            "\x08": "backspace",
            "\x1b[3~": "delete",
            "\x1b[D": "left", "\x1bOD": "left",
            "\x1b[C": "right", "\x1bOC": "right",
            "\x1b[A": "up", "\x1bOA": "up",
            "\x1b[B": "down", "\x1bOB": "down",
            "\x1b[H": "home", "\x1bOH": "home", "\x1b[1~": "home", "\x01": "home",
            "\x1b[F": "end", "\x1bOF": "end", "\x1b[4~": "end", "\x05": "end",
            "\x15": "ctrl_u",
            "\x0b": "ctrl_k",
            "\x17": "ctrl_w",
            "\x03": "ctrl_c",
            "\x07": "ctrl_g",
            "\x1b": "esc",
        }
        for raw, name in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(cp.tokenize_composer_input(raw), [name])

    def test_plain_characters_including_korean_are_single_tokens(self) -> None:
        self.assertEqual(cp.tokenize_composer_input("가a"), ["가", "a"])

    def test_sgr_mouse_report_is_a_mouse_event(self) -> None:
        self.assertEqual(cp.tokenize_composer_input("\x1b[<64;10;5M"), [MouseEvent(64, 10, 5, True)])

    def test_unknown_sequences_are_swallowed(self) -> None:
        self.assertEqual(cp.tokenize_composer_input("\x1b[2~x"), ["x"])  # Insert
        self.assertEqual(cp.tokenize_composer_input("\x1bOPx"), ["x"])  # F1 (SS3)

    def test_escape_before_an_ordinary_character_is_esc_then_the_character(self) -> None:
        self.assertEqual(cp.tokenize_composer_input("\x1bx"), ["esc", "x"])

    def test_unfinished_paste_is_left_out_of_the_tokens(self) -> None:
        self.assertEqual(cp.tokenize_composer_input("a\x1b[200~xy"), ["a"])

    def test_incomplete_tail_holds_back_an_open_paste(self) -> None:
        text = "abc\x1b[200~par"
        self.assertEqual(cp.incomplete_composer_tail(text), 3)
        self.assertEqual(cp.incomplete_composer_tail("abc\x1b[200~x\x1b[201~"), len("abc\x1b[200~x\x1b[201~"))

    def test_incomplete_tail_holds_back_a_split_marker_and_a_partial_mouse_report(self) -> None:
        self.assertEqual(cp.incomplete_composer_tail("ab\x1b[20"), 2)
        self.assertEqual(cp.incomplete_composer_tail("ab\x1b[<0;1"), 2)

    def test_a_lone_escape_is_not_held_back(self) -> None:
        self.assertEqual(cp.incomplete_composer_tail("ab\x1b"), len("ab\x1b"))


class RenderTests(unittest.TestCase):
    def frame(self, state: cp.ComposerState, cols: int, rows: int, now: float = 0.0) -> tuple[list[str], tuple[int, int]]:
        text, cursor = cp.render_composer(state, cols, rows, now=now)
        return strip_ansi(text).split("\n"), cursor

    def test_five_rows_are_header_two_or_three_input_rows_and_footer(self) -> None:
        state = cp.ComposerState()
        state.set_text("hello")
        lines, _cursor = self.frame(state, 60, 5)
        self.assertEqual(len(lines), 5)
        self.assertIn("Composer", lines[0])
        self.assertIn("F5 Hide", lines[0])
        self.assertTrue(lines[1].startswith("❯ hello"))
        self.assertIn("Enter Send", lines[4])

    def test_small_heights_drop_the_footer_and_then_the_header(self) -> None:
        state = cp.ComposerState()
        state.set_text("hi")
        self.assertEqual(len(self.frame(state, 40, 4)[0]), 4)
        lines3, _ = self.frame(state, 40, 3)
        self.assertEqual(len(lines3), 3)
        self.assertIn("Composer", lines3[0])
        self.assertNotIn("Enter Send", "".join(lines3))
        lines2, _ = self.frame(state, 40, 2)
        self.assertEqual(len(lines2), 2)
        self.assertIn("Composer", lines2[0])
        lines1, cursor = self.frame(state, 40, 1)
        self.assertEqual(len(lines1), 1)
        self.assertTrue(lines1[0].startswith("❯ hi"))
        self.assertEqual(cursor, (1, 5))

    def test_empty_buffer_shows_the_placeholder(self) -> None:
        lines, _ = self.frame(cp.ComposerState(), 70, 5)
        self.assertIn("Type prompt", lines[1])

    def test_cursor_position_is_one_based_and_accounts_for_the_header_and_prefix(self) -> None:
        state = cp.ComposerState()
        state.set_text("ab")
        _lines, cursor = self.frame(state, 40, 5)
        self.assertEqual(cursor, (2, 5))  # row 2 (below the header), column 2 + prefix 2 + 1

    def test_cjk_cursor_uses_display_columns(self) -> None:
        state = cp.ComposerState()
        state.set_text("가나")
        _lines, cursor = self.frame(state, 40, 5)
        self.assertEqual(cursor, (2, 2 + 4 + 1))

    def test_viewport_scrolls_only_as_far_as_needed_to_show_the_cursor(self) -> None:
        state = cp.ComposerState()
        state.set_text("\n".join(f"line{n}" for n in range(10)))
        lines, cursor = self.frame(state, 40, 5)  # viewport is 3 rows
        self.assertEqual(state.scroll_row, 7)
        self.assertIn("line7", lines[1])
        self.assertIn("line9", lines[3])
        self.assertEqual(cursor[0], 4)

    def test_scrolling_back_up_follows_the_cursor(self) -> None:
        state = cp.ComposerState()
        state.set_text("\n".join(f"line{n}" for n in range(10)))
        self.frame(state, 40, 5)
        state.row = 1
        state.col = 0
        self.frame(state, 40, 5)
        self.assertEqual(state.scroll_row, 1)

    def test_every_line_is_exactly_as_wide_as_the_terminal(self) -> None:
        state = cp.ComposerState()
        state.set_text("안녕하세요 hello 世界\n" + "가" * 30)
        for cols in (10, 17, 40):
            lines, _ = self.frame(state, cols, 6)
            for line in lines:
                with self.subTest(cols=cols, line=line):
                    self.assertEqual(display_width(line), cols)

    def test_only_the_sixteen_colour_sgr_codes_are_used(self) -> None:
        state = cp.ComposerState()
        state.set_text("x")
        state.notice = "err"
        text, _ = cp.render_composer(state, 40, 5, now=0.0)
        self.assertNotIn("38;", text)
        self.assertNotIn("48;", text)
        self.assertNotIn("\x1b[38", text)

    def test_notice_shows_in_the_footer_until_it_expires(self) -> None:
        state = cp.ComposerState()
        state.set_notice("Sent ✓", duration=2.0, now=10.0)
        lines, _ = self.frame(state, 40, 5, now=11.0)
        self.assertIn("Sent ✓", lines[4])
        lines, _ = self.frame(state, 40, 5, now=13.0)
        self.assertIn("Enter Send", lines[4])

    def test_error_notice_is_coloured_red_and_success_green(self) -> None:
        state = cp.ComposerState()
        state.set_notice("boom", error=True, now=0.0)
        text, _ = cp.render_composer(state, 40, 5, now=0.0)
        self.assertIn("\x1b[31mboom", text)
        state.set_notice("ok", error=False, now=0.0)
        text, _ = cp.render_composer(state, 40, 5, now=0.0)
        self.assertIn("\x1b[32mok", text)

    def test_tiny_terminals_render_without_error(self) -> None:
        state = cp.ComposerState()
        state.set_text("가나다")
        for cols, rows in ((1, 1), (3, 2), (2, 9)):
            with self.subTest(cols=cols, rows=rows):
                lines, _ = self.frame(state, cols, rows)
                self.assertEqual(len(lines), rows)
                self.assertTrue(all(display_width(line) <= cols for line in lines))

    def test_once_frame_from_the_cli_is_printed(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["--pane", "composer", "--once", "--cols", "40", "--rows", "5"])
        self.assertEqual(code, 0)
        self.assertEqual(len(out.getvalue().splitlines()), 5)
        self.assertIn("Composer", out.getvalue())


class FakeCentre:
    """Records tmux and buffer-load calls; answers the centre lookup and copy-mode query."""

    def __init__(self, centre: str = "%7", in_mode: str = "0", load_fails: bool = False,
                 options: dict[str, str] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.loads: list[tuple[list[str], str]] = []
        self.in_mode = in_mode
        self.load_fails = load_fails
        self.options = {"@agy_center": centre} if options is None else options

    def runner(self, argv: list[str]) -> subprocess.CompletedProcess:
        command = argv[3:]
        self.calls.append(command)
        if command[0] == "show-options":
            value = self.options.get(command[-1], "")
            return subprocess.CompletedProcess(argv, 0, value + "\n", "")
        if command[0] == "display-message":
            return subprocess.CompletedProcess(argv, 0, self.in_mode + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def input_runner(self, argv: list[str], data: str) -> subprocess.CompletedProcess:
        self.loads.append((argv[3:], data))
        code = 1 if self.load_fails else 0
        return subprocess.CompletedProcess(argv, code, "", "no space" if self.load_fails else "")

    def tmux(self) -> tl.Tmux:
        return tl.Tmux(runner=self.runner, input_runner=self.input_runner)

    def commands(self, name: str) -> list[list[str]]:
        return [c for c in self.calls if c[0] == name]


class SendPromptTests(unittest.TestCase):
    def test_text_goes_through_the_named_buffer_then_bracketed_paste_then_enter(self) -> None:
        fake = FakeCentre()
        centre = cp.send_prompt_to_center(fake.tmux(), "hello\nworld", submit_delay=0)
        self.assertEqual(centre, "%7")
        self.assertEqual(fake.loads, [(["load-buffer", "-b", "agy-composer", "-"], "hello\nworld")])
        paste = next(c for c in fake.calls if c[0] == "paste-buffer")
        self.assertEqual(paste, ["paste-buffer", "-p", "-d", "-r", "-b", "agy-composer", "-t", "%7"])
        self.assertEqual(fake.calls[-1], ["send-keys", "-t", "%7", "Enter"])
        self.assertLess(fake.calls.index(paste), fake.calls.index(["send-keys", "-t", "%7", "Enter"]))

    def test_a_centre_in_copy_mode_is_returned_to_normal_before_pasting(self) -> None:
        fake = FakeCentre(in_mode="1")
        cp.send_prompt_to_center(fake.tmux(), "x", submit_delay=0)
        quit_mode = ["copy-mode", "-q", "-t", "%7"]
        self.assertIn(quit_mode, fake.calls)
        self.assertLess(fake.calls.index(quit_mode), fake.calls.index(
            ["paste-buffer", "-p", "-d", "-r", "-b", "agy-composer", "-t", "%7"]))

    def test_a_centre_not_in_copy_mode_is_left_alone(self) -> None:
        fake = FakeCentre(in_mode="0")
        cp.send_prompt_to_center(fake.tmux(), "x", submit_delay=0)
        self.assertEqual(fake.commands("copy-mode"), [])

    def test_the_centre_is_looked_up_on_every_send(self) -> None:
        fake = FakeCentre(centre="%7")
        tmux = fake.tmux()
        cp.send_prompt_to_center(tmux, "one", submit_delay=0)
        fake.options["@agy_center"] = "%9"  # a conversation switch moved the centre
        cp.send_prompt_to_center(tmux, "two", submit_delay=0)
        targets = [c[c.index("-t") + 1] for c in fake.commands("send-keys")]
        self.assertEqual(targets, ["%7", "%9"])

    def test_no_centre_is_a_clear_error_and_nothing_is_pasted(self) -> None:
        fake = FakeCentre(centre="")
        with self.assertRaises(tl.TmuxError) as ctx:
            cp.send_prompt_to_center(fake.tmux(), "x", submit_delay=0)
        self.assertIn("@agy_center", str(ctx.exception))
        self.assertEqual(fake.loads, [])
        self.assertEqual(fake.commands("paste-buffer"), [])

    def test_a_failed_load_raises_before_any_paste_or_enter(self) -> None:
        fake = FakeCentre(load_fails=True)
        with self.assertRaises(tl.TmuxError):
            cp.send_prompt_to_center(fake.tmux(), "x", submit_delay=0)
        self.assertEqual(fake.commands("paste-buffer"), [])
        self.assertEqual(fake.commands("send-keys"), [])

    def test_only_the_composer_buffer_is_ever_named(self) -> None:
        fake = FakeCentre()
        cp.send_prompt_to_center(fake.tmux(), "x", submit_delay=0)
        for command in fake.calls:
            if "-b" in command:
                self.assertEqual(command[command.index("-b") + 1], "agy-composer")
        self.assertNotIn("set-buffer", [c[0] for c in fake.calls])

    def test_submit_delay_waits_before_enter(self) -> None:
        fake = FakeCentre()
        with mock.patch.object(cp.time, "sleep") as sleep:
            cp.send_prompt_to_center(fake.tmux(), "x", submit_delay=0.25)
        sleep.assert_called_once_with(0.25)

    def test_focus_flag_selects_the_centre_afterwards(self) -> None:
        fake = FakeCentre()
        cp.send_prompt_to_center(fake.tmux(), "x", submit_delay=0, focus_center=True)
        self.assertEqual(fake.calls[-1], ["select-pane", "-t", "%7"])

    def test_focus_center_pane_selects_the_live_centre(self) -> None:
        fake = FakeCentre(centre="%4")
        self.assertEqual(cp.focus_center_pane(fake.tmux()), "%4")
        self.assertEqual(fake.calls[-1], ["select-pane", "-t", "%4"])


class LoadBufferTests(unittest.TestCase):
    def test_load_buffer_passes_the_text_on_stdin_to_the_named_buffer(self) -> None:
        fake = FakeCentre()
        fake.tmux().load_buffer("안녕\n", buffer_name="agy-composer")
        self.assertEqual(fake.loads, [(["load-buffer", "-b", "agy-composer", "-"], "안녕\n")])

    def test_load_buffer_defaults_to_the_composer_buffer(self) -> None:
        self.assertEqual(tl.COMPOSER_BUFFER_NAME, "agy-composer")
        fake = FakeCentre()
        fake.tmux().load_buffer("x")
        self.assertEqual(fake.loads[0][0][2], "agy-composer")

    def test_load_buffer_failure_raises_tmux_error(self) -> None:
        fake = FakeCentre(load_fails=True)
        with self.assertRaises(tl.TmuxError) as ctx:
            fake.tmux().load_buffer("x")
        self.assertIn("no space", str(ctx.exception))


class ComposerAppTests(unittest.TestCase):
    def make_app(self, fake: FakeCentre | None = None) -> tuple[cp.ComposerApp, FakeCentre]:
        fake = fake or FakeCentre()
        return cp.ComposerApp(fake.tmux(), fd=0), fake

    def test_typing_builds_the_buffer(self) -> None:
        app, _ = self.make_app()
        app.feed("héllo")
        self.assertEqual(app.state.text, "héllo")

    def test_enter_sends_the_text_and_reports_success(self) -> None:
        app, fake = self.make_app()
        app.feed("ship it\r")
        self.assertEqual(app.state.text, "")
        self.assertEqual(app.state.history, ["ship it"])
        self.assertEqual(app.state.notice, cp.SENT_NOTICE)
        self.assertFalse(app.state.notice_is_error)
        self.assertEqual(fake.loads[0][1], "ship it")
        self.assertEqual(fake.calls[-1], ["send-keys", "-t", "%7", "Enter"])

    def test_a_failed_send_keeps_the_text_for_a_retry(self) -> None:
        fake = FakeCentre(centre="")  # no centre: the send fails
        app, _ = self.make_app(fake)
        app.feed("keep me\r")
        self.assertEqual(app.state.text, "keep me")
        self.assertEqual(app.state.history, [])
        self.assertTrue(app.state.notice_is_error)
        self.assertIn("@agy_center", app.state.notice)

    def test_blank_enter_does_nothing(self) -> None:
        app, fake = self.make_app()
        app.feed("   \r")
        self.assertEqual(fake.loads, [])
        self.assertEqual(app.state.text, "   ")

    def test_shift_enter_and_alt_enter_insert_newlines_without_sending(self) -> None:
        app, fake = self.make_app()
        app.feed("a\x1b[13;2ub\x1b\rc\nd")
        self.assertEqual(app.state.lines, ["a", "b", "c", "d"])
        self.assertEqual(fake.loads, [])

    def test_a_paste_keeps_its_newlines_and_does_not_send(self) -> None:
        app, fake = self.make_app()
        app.feed("\x1b[200~line one\nline two\x1b[201~")
        self.assertEqual(app.state.lines, ["line one", "line two"])
        self.assertEqual(fake.loads, [])

    def test_a_paste_split_across_reads_is_assembled(self) -> None:
        app, _ = self.make_app()
        app.feed("\x1b[200~ab")
        self.assertEqual(app.state.text, "")  # held until the end marker arrives
        app.feed("c\x1b[201~")
        self.assertEqual(app.state.text, "abc")

    def test_an_escape_sequence_split_across_reads_is_assembled(self) -> None:
        app, _ = self.make_app()
        app.feed("ab\x1b[")
        app.feed("D")  # left arrow
        app.feed("X")
        self.assertEqual(app.state.text, "aXb")

    def test_ctrl_c_clears_and_never_exits(self) -> None:
        app, _ = self.make_app()
        app.feed("draft\x03")
        self.assertEqual(app.state.text, "")
        self.assertTrue(app._running)

    def test_ctrl_g_focuses_the_centre(self) -> None:
        app, fake = self.make_app()
        app.feed("\x07")
        self.assertEqual(fake.calls[-1], ["select-pane", "-t", "%7"])

    def test_wheel_moves_the_cursor_within_the_buffer(self) -> None:
        app, _ = self.make_app()
        app.feed("a\nb\nc\nd\ne")
        app.feed("\x1b[<64;1;1M")  # wheel up: three lines
        self.assertEqual(app.state.row, 1)
        app.feed("\x1b[<65;1;1M")  # wheel down
        self.assertEqual(app.state.row, 4)

    def test_ctrl_u_and_ctrl_w_edit_the_buffer(self) -> None:
        app, _ = self.make_app()
        app.feed("one two\x17")
        self.assertEqual(app.state.text, "one ")
        app.feed("\x15")
        self.assertEqual(app.state.text, "")

    def test_escape_dismisses_the_notice(self) -> None:
        app, _ = self.make_app()
        app.state.set_notice("Sent ✓", duration=60)
        app.feed("\x1b")
        self.assertEqual(app.state.notice_until, 0.0)

    def test_eof_on_the_terminal_stops_the_loop(self) -> None:
        read_fd, write_fd = os.pipe()
        try:
            os.close(write_fd)  # EOF
            app = cp.ComposerApp(tl.Tmux(runner=FakeCentre().runner), fd=read_fd)
            app._read_input()
            self.assertFalse(app._running)
        finally:
            os.close(read_fd)

    def test_bytes_read_from_the_terminal_are_decoded_incrementally(self) -> None:
        read_fd, write_fd = os.pipe()
        try:
            encoded = "가".encode("utf-8")  # three bytes, delivered in two reads
            os.write(write_fd, encoded[:1])
            app, _ = self.make_app()
            app.fd = read_fd
            app._read_input()
            self.assertEqual(app.state.text, "")
            os.write(write_fd, encoded[1:])
            app._read_input()
            self.assertEqual(app.state.text, "가")
        finally:
            os.close(read_fd)
            os.close(write_fd)


if __name__ == "__main__":
    unittest.main()
