"""Tests for the pure ANSI renderer: width helpers, wrapping, and frame geometry."""

from __future__ import annotations

import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_tui.data import (  # noqa: E402
    ALL_WORKSPACES,
    ContextStats,
    ConversationSummary,
    QuotaInfo,
    TranscriptMessage,
)
from agy_tui.ui import (  # noqa: E402
    ViewState,
    char_width,
    display_width,
    list_window,
    pad_width,
    relative_time,
    render_screen,
    strip_ansi,
    truncate_width,
    wrap_width,
)

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
SIZES = [(120, 35), (95, 28), (70, 24), (60, 20), (59, 18), (40, 12), (20, 8), (5, 3), (1, 1)]
ANSI_SGR = re.compile(r"\x1b\[[0-9;]*m")


def conv(cid: str, title: str, ws: str, *, running: bool = False, minutes: int = 5, steps: int = 7) -> ConversationSummary:
    return ConversationSummary(
        conversation_id=cid,
        title=title,
        preview=title,
        step_count=steps,
        last_modified_time=NOW - timedelta(minutes=minutes),
        workspace_path=ws,
        project_id="default-cli-project",
        status="CASCADE_RUN_STATUS_RUNNING" if running else "CASCADE_RUN_STATUS_IDLE",
        parent_conversation_id="",
    )


def sample_state(**overrides) -> ViewState:
    conversations = [
        conv("aaaa1111-0000", "Building Agy TUI Launcher", "/home/u/Project/agy-tui", running=True),
        conv("bbbb2222-0000", "한글 제목이 아주 길어서 잘려야 하는 대화 제목입니다", "/home/u/Project/한국어 프로젝트"),
        conv("cccc3333-0000", "CJK 漢字テスト 全角文字の幅", "/home/u/Project/agy-tui", minutes=3000),
    ]
    transcript = [
        TranscriptMessage(0, "user", "패키지 최신화하고 전부 업데이트해줘 " * 6, NOW),
        TranscriptMessage(1, "assistant", "네, 완료했습니다. 漢字とひらがなが混在する文章です。 " * 4, NOW,
                          ("run_command", "view_file")),
        TranscriptMessage(2, "tool", "", NOW, ("write_to_file",)),
    ]
    stats = ContextStats(
        conversation_id="aaaa1111-0000",
        model="gemini-4-hydrogen-high",
        input_tokens=11789,
        cache_read_tokens=1211,
        output_tokens=565,
        context_tokens=13000,
        estimated_window=1_000_000,
        usage_pct=1.3,
        turn_count=3,
        last_turn_at=NOW,
        has_data=True,
    )
    base = dict(
        conversations=conversations,
        workspaces=[ALL_WORKSPACES, "/home/u/Project/agy-tui", "/home/u/Project/한국어 프로젝트"],
        selected=1,
        transcript=(transcript, stats),
        quota=QuotaInfo("Gemini 4 Hydrogen (High)", 90.8, 42.0, NOW),
        refresh_in=9,
        now=NOW,
    )
    base.update(overrides)
    return ViewState(**base)


def assert_frame_fits(test: unittest.TestCase, frame: str, cols: int, rows: int) -> None:
    lines = frame.split("\n")
    test.assertLessEqual(len(lines), rows, f"too many lines at {cols}x{rows}")
    for number, line in enumerate(lines):
        width = display_width(line)
        test.assertLessEqual(width, cols, f"line {number} is {width} cols at {cols}x{rows}: {strip_ansi(line)!r}")
        test.assertNotIn("\n", line)
        test.assertNotIn("\r", line)


class WidthHelperTests(unittest.TestCase):
    def test_char_width_classes(self) -> None:
        self.assertEqual(char_width("A"), 1)
        self.assertEqual(char_width("한"), 2)
        self.assertEqual(char_width("漢"), 2)
        self.assertEqual(char_width("\x00"), 0)
        self.assertEqual(char_width("́"), 0)  # combining acute accent
        self.assertEqual(char_width("─"), 1)  # box drawing is ambiguous-width, treated as 1
        self.assertEqual(char_width("█"), 1)

    def test_display_width_counts_cjk_as_double_and_ignores_ansi(self) -> None:
        self.assertEqual(display_width("한글"), 4)
        self.assertEqual(display_width("a한b"), 4)
        self.assertEqual(display_width("\x1b[7mab\x1b[0m"), 2)
        self.assertEqual(display_width("\x1b[1;31m한\x1b[0m"), 2)

    def test_truncate_width(self) -> None:
        self.assertEqual(truncate_width("abc", 3), "abc")
        self.assertEqual(truncate_width("abcd", 3), "ab…")
        self.assertEqual(truncate_width("한글테스트", 5), "한글…")
        self.assertEqual(display_width(truncate_width("한글테스트", 5)), 5)
        self.assertEqual(truncate_width("한글", 3), "한…")
        self.assertEqual(truncate_width("abc", 0), "")
        self.assertEqual(truncate_width("abcdef", 1), "…")

    def test_pad_width(self) -> None:
        self.assertEqual(pad_width("a", 3), "a  ")
        self.assertEqual(pad_width("한", 4), "한  ")
        self.assertEqual(display_width(pad_width("가나다라", 5)), 5)
        self.assertEqual(pad_width("가나다라", 5), "가나…")
        self.assertEqual(pad_width("x", 0), "")

    def test_wrap_width_respects_cjk_and_words(self) -> None:
        self.assertEqual(wrap_width("hello world foo", 7), ["hello", "world", "foo"])
        wrapped = wrap_width("가나다라마바사", 4)
        self.assertEqual(wrapped, ["가나", "다라", "마바", "사"])
        for line in wrap_width("漢字テスト 全角文字の幅を確認する文章です", 9):
            self.assertLessEqual(display_width(line), 9)
        self.assertEqual(wrap_width("", 5), [""])
        self.assertEqual(wrap_width("a\nb", 5), ["a", "b"])
        self.assertEqual(wrap_width("x", 0), [""])
        # A single word longer than the column budget is hard-broken, never dropped.
        self.assertEqual("".join(wrap_width("abcdefghij", 4)), "abcdefghij")

    def test_relative_time_and_list_window(self) -> None:
        self.assertEqual(relative_time(NOW - timedelta(seconds=10), NOW), "just now")
        self.assertEqual(relative_time(NOW - timedelta(minutes=5), NOW), "5m ago")
        self.assertEqual(relative_time(NOW - timedelta(hours=3), NOW), "3h ago")
        self.assertEqual(relative_time(NOW - timedelta(days=2), NOW), "2d ago")
        self.assertEqual(relative_time(None, NOW), "unknown")
        self.assertEqual(list_window(0, 5, 3, 10), 0)
        self.assertEqual(list_window(9, 0, 3, 10), 7)
        self.assertEqual(list_window(4, 0, 3, 10), 2)
        self.assertEqual(list_window(1, 8, 3, 10), 1)


class FrameGeometryTests(unittest.TestCase):
    def test_required_sizes_have_exact_line_count_and_width(self) -> None:
        for cols, rows in [(120, 35), (95, 28), (70, 24)]:
            with self.subTest(cols=cols, rows=rows):
                state = sample_state()
                frame = render_screen(state, cols, rows)
                assert_frame_fits(self, frame, cols, rows)
                self.assertEqual(len(frame.split("\n")), rows)

    def test_every_state_variant_fits_every_size(self) -> None:
        variants = {
            "default": sample_state(),
            "new-session": sample_state(selected=0),
            "center-focus": sample_state(focus="center", transcript_scroll=500),
            "right-focus": sample_state(focus="right"),
            "searching": sample_state(search_mode=True, query="한글"),
            "message": sample_state(message="o needs xfce4-terminal and $DISPLAY"),
            "no-data": sample_state(transcript=None, quota=None),
            "empty": sample_state(conversations=[], selected=0, workspaces=[ALL_WORKSPACES]),
            "all-cjk-ws": sample_state(workspace_index=2, selected=1),
        }
        for name, state in variants.items():
            for cols, rows in SIZES:
                with self.subTest(variant=name, cols=cols, rows=rows):
                    frame = render_screen(state, cols, rows)
                    assert_frame_fits(self, frame, cols, rows)
                    self.assertEqual(len(frame.split("\n")), rows)

    def test_three_panel_borders_line_up_in_ascii_rows(self) -> None:
        state = sample_state(
            conversations=[conv("x", "ascii only title", "/w/a")],
            transcript=([TranscriptMessage(0, "user", "hello", NOW)], None),
        )
        cols = 120
        left = cols * 28 // 100  # 33 columns
        center = cols - 2 * left - 2  # 52 columns
        second_border = left + 1 + center  # 86
        frame = render_screen(state, cols, 20)
        rows = [strip_ansi(line) for line in frame.split("\n")]
        body = rows[1:-1]  # skip the top bar and the one-line footer
        self.assertTrue(body)
        for plain in body:
            self.assertEqual(plain[left], "│", repr(plain))
            self.assertEqual(plain[second_border], "│", repr(plain))

    def test_korean_rows_still_fit_when_columns_are_cjk(self) -> None:
        state = sample_state(selected=2)
        frame = render_screen(state, 95, 28)
        assert_frame_fits(self, frame, 95, 28)
        self.assertIn("Context Monitor", strip_ansi(frame))
        self.assertIn("Quota (agy.json)", strip_ansi(frame))

    def test_sgr_codes_only_use_standard_16_colour_palette(self) -> None:
        frame = render_screen(sample_state(focus="right"), 120, 35)
        for code in ANSI_SGR.findall(frame):
            params = [int(p) for p in code[2:-1].split(";") if p]
            for value in params:
                self.assertIn(value, {0, 1, 2, 7, 31, 32, 33, 34, 35, 36}, code)

    def test_selection_is_reverse_video(self) -> None:
        state = sample_state(conversations=[conv("solo", "Only one", "/w/a")], selected=1)
        frame = render_screen(state, 120, 35)
        self.assertIn("\x1b[7m", frame)
        self.assertIn("Only one", strip_ansi(frame))

    def test_render_updates_scroll_bookkeeping(self) -> None:
        state = sample_state(focus="center", transcript_scroll=10_000)
        render_screen(state, 120, 35)
        self.assertLess(state.transcript_scroll, 10_000)
        self.assertGreaterEqual(state.transcript_scroll, 0)


if __name__ == "__main__":
    unittest.main()
