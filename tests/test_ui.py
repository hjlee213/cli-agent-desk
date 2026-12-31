"""Tests for the pure ANSI renderer: width helpers, wrapping, and frame geometry."""

from __future__ import annotations

import dataclasses
import random
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import ui as ui_mod  # noqa: E402
from cli_agent_desk.data import (  # noqa: E402
    ALL_WORKSPACES,
    ContextStats,
    QuotaInfo,
    TranscriptMessage,
)
from cli_agent_desk.providers.agy import AGY_LABELS  # noqa: E402
from cli_agent_desk.providers.base import UiLabels  # noqa: E402
from cli_agent_desk.providers.claude import CLAUDE_LABELS  # noqa: E402
from cli_agent_desk.ui import (  # noqa: E402
    ViewState,
    char_width,
    display_width,
    emit,
    fit_line,
    list_window,
    pad_width,
    relative_time,
    render_pane,
    render_screen,
    selected_item,
    strip_ansi,
    truncate_width,
    wrap_width,
)
from helpers import RUNNING, WAITING, conv, palette_violations  # noqa: E402

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
SIZES = [(120, 35), (95, 28), (70, 24), (60, 20), (59, 18), (40, 12), (20, 8), (5, 3), (1, 1)]
ANSI_SGR = re.compile(r"\x1b\[[0-9;]*m")


def sample_state(**overrides) -> ViewState:
    conversations = [
        conv("aaaa1111-0000", "/home/u/Project/agy-tui", title="Building Agy TUI Launcher", status=RUNNING),
        conv("bbbb2222-0000", "/home/u/Project/한국어 프로젝트", title="한글 제목이 아주 길어서 잘려야 하는 대화 제목입니다"),
        conv("cccc3333-0000", "/home/u/Project/agy-tui", title="CJK 漢字テスト 全角文字の幅", last_modified_time=NOW - timedelta(minutes=3000)),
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
            conversations=[conv("x", "/w/a", title="ascii only title")],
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
        for labels in (CLAUDE_LABELS, AGY_LABELS):
            with self.subTest(provider=labels.provider):
                frame = render_screen(sample_state(focus="right", labels=labels), 120, 35)
                for code in ANSI_SGR.findall(frame):
                    # The provider accent and its mascot blocks are the only 256-colour codes allowed.
                    self.assertEqual(palette_violations(code, labels), [], code)

    def test_provider_accent_colours_the_chrome(self) -> None:
        claude = render_screen(sample_state(labels=CLAUDE_LABELS), 120, 35)
        agy = render_screen(sample_state(labels=AGY_LABELS), 120, 35)
        self.assertIn("\x1b[38;5;173m", claude)  # the [▼] pill and the focus rule
        self.assertIn("\x1b[1;38;5;173m", claude)  # BOLD joined with the accent, as the Agent: prefix
        self.assertNotIn("38;5;39", claude)
        self.assertIn("\x1b[38;5;39m", agy)
        self.assertNotIn("38;5;173", agy)
        # Same layout: the provider wording differs, so compare line count and column widths rather than the text.
        widths = [[display_width(line) for line in strip_ansi(frame).split("\n")] for frame in (claude, agy)]
        self.assertEqual(widths[0], widths[1])
        for frame in (claude, agy):
            for code in ANSI_SGR.findall(frame):
                self.assertNotIn("36", code[2:-1].split(";"), code)  # the old CYAN no longer paints chrome

    def test_accent_combines_with_reverse_on_the_selected_row(self) -> None:
        frame = render_screen(sample_state(labels=CLAUDE_LABELS, selected=0), 120, 35)
        self.assertIn("\x1b[7;38;5;173m+ New Conversation", frame)

    def test_selection_is_reverse_video(self) -> None:
        state = sample_state(conversations=[conv("solo", "/w/a", title="Only one")], selected=1)
        frame = render_screen(state, 120, 35)
        self.assertIn("\x1b[7m", frame)
        self.assertIn("Only one", strip_ansi(frame))

    def test_render_updates_scroll_bookkeeping(self) -> None:
        state = sample_state(focus="center", transcript_scroll=10_000)
        render_screen(state, 120, 35)
        self.assertLess(state.transcript_scroll, 10_000)
        self.assertGreaterEqual(state.transcript_scroll, 0)


def _reference_break(text: str, max_w: int) -> int:
    """The original quadratic wrap helper, kept here as the behaviour the fast version must match."""
    width = 0
    fit = 0
    for i, ch in enumerate(text):
        width += char_width(ch)
        if width > max_w:
            break
        fit = i + 1
    fit = max(fit, 1)
    if fit >= len(text):
        return len(text)
    if text[fit] == " ":
        return fit
    space = text.rfind(" ", 1, fit)
    return space if space > 0 else fit


def _reference_wrap(text: str, max_w: int) -> list[str]:
    if max_w <= 0:
        return [""]
    lines: list[str] = []
    for para in text.split("\n"):
        rest = para.rstrip()
        if not rest:
            lines.append("")
            continue
        while display_width(rest) > max_w:
            cut = _reference_break(rest, max_w)
            lines.append(rest[:cut].rstrip())
            rest = rest[cut:].lstrip(" ")
        lines.append(rest)
    return lines or [""]


class RenderHotPathTests(unittest.TestCase):
    def test_printable_ascii_is_one_column_and_controls_are_zero(self) -> None:
        for code in range(0x20, 0x7F):
            self.assertEqual(char_width(chr(code)), 1, hex(code))
        self.assertEqual(char_width("\x1b"), 0)
        self.assertEqual(char_width("\x7f"), 0)

    def test_fit_line_merges_only_adjacent_runs_with_equal_codes(self) -> None:
        self.assertEqual(fit_line([("ab", "1"), ("cd", "1"), ("e", "2")], 5), [("abcd", "1"), ("e", "2")])
        self.assertEqual(fit_line([("ab", "1"), ("cd", "1"), ("e", "2")], 7),
                         [("abcd", "1"), ("e", "2"), ("  ", "")])
        self.assertEqual(fit_line([("abcdef", "")], 4), [("abc…", "")])

    def test_selected_item_builds_the_visible_list_once(self) -> None:
        state = ViewState(conversations=[conv("a", "/w", title="A"), conv("b", "/w", title="B")], selected=2)
        with mock.patch.object(ui_mod, "visible_items", wraps=ui_mod.visible_items) as spy:
            item = selected_item(state)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(item.conversation_id, "b")

    def test_list_rows_name_the_workspace_instead_of_the_step_count(self) -> None:
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        state = ViewState(conversations=[conv("a", "/w/alpha", title="A", step_count=7)], now=now)
        plain = strip_ansi(render_pane("left", state, 40, 20))
        self.assertIn("· alpha", plain)
        self.assertNotIn("steps", plain)

    def test_meta_line_under_a_title_is_gray(self) -> None:
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        state = ViewState(conversations=[conv("a", "/w/alpha", title="A")], now=now)
        self.assertRegex(render_pane("left", state, 40, 20), r"\x1b\[38;5;245m  [^\x1b]*· alpha")

    def test_the_list_marker_tells_busy_waiting_open_and_closed_apart(self) -> None:
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        items = [
            conv("a", "/w/alpha", title="Busy", status=RUNNING, is_alive=True),
            conv("b", "/w/alpha", title="Asking", status=WAITING, is_alive=True, waiting_for="input needed"),
            conv("c", "/w/alpha", title="Open", is_alive=True),
            conv("d", "/w/alpha", title="Closed"),
        ]
        frame = render_pane("left", ViewState(conversations=items, now=now), 40, 30)
        self.assertIn("\x1b[32m◉ \x1b[0mBusy", frame)  # green running, same shape as a pinned one
        self.assertIn("\x1b[38;5;178m◆ \x1b[0mAsking", frame)
        self.assertIn("\x1b[38;5;245m● \x1b[0mOpen", frame)  # gray: the process is open but not working
        self.assertIn("\x1b[2m○ \x1b[0mClosed", frame)  # dim: nothing is running

    def test_the_run_status_shows_what_a_waiting_conversation_waits_for(self) -> None:
        for reason in ("input needed", "permission prompt"):
            with self.subTest(reason=reason):
                waiting = conv("w", "/w/one", title="W", status=WAITING, waiting_for=reason, is_alive=True)
                plain = strip_ansi(render_pane("right", pane_state(CLAUDE_LABELS, pinned=waiting), 40, 30))
                self.assertIn("Run status: WAITING", plain)
                self.assertIn(reason, plain)
        self.assertIn("Run status: RUNNING", strip_ansi(render_pane("right", pane_state(CLAUDE_LABELS), 40, 30)))
        idle = conv("i", "/w/one", title="I")
        plain = strip_ansi(render_pane("right", pane_state(CLAUDE_LABELS, pinned=idle), 40, 30))
        self.assertIn("Run status: IDLE", plain)

    def test_wrap_width_matches_the_original_algorithm(self) -> None:
        rng = random.Random(7)
        alphabet = "ab  c漢字\n"
        for _ in range(400):
            text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 80)))
            max_w = rng.randint(1, 12)
            with self.subTest(text=text, max_w=max_w):
                self.assertEqual(wrap_width(text, max_w), _reference_wrap(text, max_w))

    def test_a_long_paragraph_wraps_without_rescanning_the_rest(self) -> None:
        self.assertEqual(wrap_width("word " * 5000, 10), ["word word"] * 2500)


def pane_state(labels: UiLabels, **overrides) -> ViewState:
    """Right pane state with a pinned conversation and no transcript, so no context bar adds '█' blocks."""
    base = dict(labels=labels, transcript=None, pinned=conv("aaaa1111-0000", "/w/one", title="Pinned", status=RUNNING))
    base.update(overrides)
    return sample_state(**base)


class BrandMascotTests(unittest.TestCase):
    """The Right pane mascot: a 3x3 grid of two-column blocks and a name, drawn only when all of it fits."""

    def test_claude_mascot_is_an_x_of_five_accent_blocks(self) -> None:
        rows = ui_mod._brand_rows(CLAUDE_LABELS, 30)
        self.assertEqual(
            [strip_ansi(emit(segs)) for segs, _base in rows],
            [" " * 12 + "██  ██", " " * 12 + "  ██  ", " " * 12 + "██  ██", " " * 12 + "claude"],
        )
        codes = [code for segs, _base in rows for text, code in segs if text == "██"]
        self.assertEqual(codes, [CLAUDE_LABELS.accent_sgr] * 5)

    def test_agy_mascot_is_an_arch_of_seven_blocks_on_a_gradient(self) -> None:
        rows = ui_mod._brand_rows(AGY_LABELS, 30)
        self.assertEqual(
            [strip_ansi(emit(segs)) for segs, _base in rows],
            [" " * 12 + "██████", " " * 12 + "██  ██", " " * 12 + "██  ██", " " * 13 + "agy"],
        )
        grid = AGY_LABELS.brand_art
        # Gradient along the path: bottom-left up, across the top, then down to bottom-right (blue first, red last).
        path = [grid[2][0], grid[1][0], grid[0][0], grid[0][1], grid[0][2], grid[1][2], grid[2][2]]
        self.assertEqual(path, ["38;5;33", "38;5;39", "38;5;43", "38;5;41", "38;5;148", "38;5;208", "38;5;196"])
        self.assertEqual(len(set(path)), 7)
        codes = [code for segs, _base in rows for text, code in segs if text == "██"]
        self.assertEqual(sorted(codes), sorted(path))

    def test_art_rows_are_six_columns_wide_before_centring(self) -> None:
        for labels in (CLAUDE_LABELS, AGY_LABELS):
            for width in (6, 7, 30):
                with self.subTest(provider=labels.provider, width=width):
                    left = (width - 6) // 2
                    rows = ui_mod._brand_rows(labels, width)
                    self.assertEqual(len(rows), 4)
                    for segs, _base in rows[:3]:
                        plain = strip_ansi(emit(segs))
                        self.assertEqual(plain[:left], " " * left)
                        self.assertEqual(display_width(plain[left:]), 6)
                        self.assertLessEqual(display_width(plain), width)
                    name = strip_ansi(emit(rows[3][0]))
                    self.assertEqual(name.index(labels.brand_name), left + (6 - len(labels.brand_name)) // 2)

    def test_no_mascot_without_art_or_six_columns(self) -> None:
        self.assertEqual(ui_mod._brand_rows(CLAUDE_LABELS, 5), [])
        self.assertEqual(len(ui_mod._brand_rows(CLAUDE_LABELS, 6)), 4)
        self.assertEqual(ui_mod._brand_rows(dataclasses.replace(CLAUDE_LABELS, brand_art=()), 30), [])
        self.assertEqual(ui_mod._brand_rows(UiLabels("x", "Quota", "Run", "Cache"), 30), [])

    def test_mascot_is_drawn_in_the_right_pane_when_there_is_room(self) -> None:
        for labels, blocks in ((CLAUDE_LABELS, 5), (AGY_LABELS, 7)):
            with self.subTest(provider=labels.provider):
                plain = strip_ansi(render_pane("right", pane_state(labels), 30, 30))
                self.assertEqual(plain.count("██"), blocks)
                self.assertTrue(any(line.strip() == labels.brand_name for line in plain.split("\n")))

    def test_mascot_is_drawn_in_a_full_screen_frame_with_its_codes(self) -> None:
        for labels in (CLAUDE_LABELS, AGY_LABELS):
            with self.subTest(provider=labels.provider):
                frame = render_screen(sample_state(labels=labels, focus="right"), 120, 35)
                for row in labels.brand_art:
                    for code in row:
                        if code:
                            self.assertIn(f"\x1b[{code}m██", frame)

    def test_mascot_appears_exactly_when_its_rows_fit_beside_the_quota(self) -> None:
        # Pane body is rows - 2 (footer). Head and body take 10 rows here; the quota block takes 4 rows plus a gap.
        for labels, blocks in ((CLAUDE_LABELS, 5), (AGY_LABELS, 7)):
            bare = dataclasses.replace(labels, brand_name="", brand_art=())
            with self.subTest(provider=labels.provider):
                short = render_pane("right", pane_state(labels), 30, 21)
                self.assertEqual(strip_ansi(short).count("██"), 0)
                self.assertIn(labels.quota_title, strip_ansi(short))  # the quota block still fits
                self.assertEqual(short, render_pane("right", pane_state(bare), 30, 21))
                tall = render_pane("right", pane_state(labels), 30, 22)
                self.assertEqual(strip_ansi(tall).count("██"), blocks)

    def test_mascot_is_all_or_nothing_and_never_pushes_the_quota_out(self) -> None:
        for labels, blocks in ((CLAUDE_LABELS, 5), (AGY_LABELS, 7)):
            bare = dataclasses.replace(labels, brand_name="", brand_art=())
            drawn = 0
            for width in (6, 7, 30):
                for rows in range(1, 41):
                    with self.subTest(provider=labels.provider, width=width, rows=rows):
                        frame = render_pane("right", pane_state(labels), width, rows)
                        assert_frame_fits(self, frame, width, rows)
                        plain = strip_ansi(frame)
                        if plain.count("██") == 0:
                            # No mascot: the frame is exactly what the pane drew before mascots existed.
                            self.assertEqual(frame, render_pane("right", pane_state(bare), width, rows))
                            continue
                        drawn += 1
                        self.assertEqual(plain.count("██"), blocks)
                        self.assertTrue(any(line.strip() == labels.brand_name for line in plain.split("\n")))
                        if labels.quota_title in strip_ansi(render_pane("right", pane_state(bare), width, rows)):
                            self.assertIn(labels.quota_title, plain)
            self.assertGreater(drawn, 0)


class QuotaHintTests(unittest.TestCase):
    """The hint under the quota title explains a missing cache instead of dropping the whole block."""

    def test_quota_hint_shows_under_the_title_only_without_quota_data(self) -> None:
        hint = "not set up (see README)"
        for labels in (CLAUDE_LABELS, AGY_LABELS):
            with self.subTest(provider=labels.provider):
                hinted = strip_ansi(render_pane("right", pane_state(labels, quota=None, quota_hint=hint), 40, 40))
                lines = [line.strip() for line in hinted.split("\n")]
                self.assertEqual(lines[lines.index(labels.quota_title) + 1], hint)
                self.assertNotIn(hint, strip_ansi(render_pane("right", pane_state(labels, quota=None), 40, 40)))
                self.assertNotIn(labels.quota_title, strip_ansi(render_pane("right", pane_state(labels, quota=None), 40, 40)))
                with_data = strip_ansi(render_pane("right", pane_state(labels, quota_hint=hint), 40, 40))
                self.assertNotIn(hint, with_data)  # figures win over the hint
                for rows in range(1, 30):
                    assert_frame_fits(self, render_pane("right", pane_state(labels, quota=None, quota_hint=hint), 24, rows), 24, rows)


class BackgroundAndPinnedMarkerTests(unittest.TestCase):
    """A background shell's marker, a pinned conversation's red marker, and the marker's two columns as a pin hit zone."""

    BACKGROUND = "CLAUDE_RUN_STATUS_BACKGROUND"
    NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    def items(self) -> list:
        return [
            conv("bg", "/w/alpha", title="Shell", status=self.BACKGROUND, is_alive=True),
            conv("idle", "/w/alpha", title="Open", is_alive=True),
            conv("busy", "/w/alpha", title="Busy", status=RUNNING, is_alive=True),
            conv("wait", "/w/alpha", title="Asking", status=WAITING, is_alive=True, waiting_for="input needed"),
            conv("closed", "/w/alpha", title="Closed"),
        ]

    def state(self, **overrides) -> ViewState:
        return ViewState(conversations=self.items(), now=self.NOW, **overrides)

    def test_a_background_shell_is_a_green_half_circle_and_adds_no_text(self) -> None:
        rows = [strip_ansi(line).rstrip() for line in render_pane("left", self.state(), 40, 30).split("\n")]
        self.assertIn("◐ Shell", rows)
        self.assertIn("\x1b[32m◐ \x1b[0mShell", render_pane("left", self.state(), 40, 30))

    def test_without_a_pin_the_other_markers_keep_their_colours(self) -> None:
        frame = render_pane("left", self.state(), 40, 30)
        self.assertIn("\x1b[38;5;245m● \x1b[0mOpen", frame)  # gray: open, not working
        self.assertIn("\x1b[32m◉ \x1b[0mBusy", frame)  # green: running, in every desk
        self.assertIn("\x1b[38;5;178m◆ \x1b[0mAsking", frame)
        self.assertIn("\x1b[2m○ \x1b[0mClosed", frame)

    def test_a_pinned_pane_is_red_in_every_state_and_the_shape_tells_which(self) -> None:
        pinned = frozenset(("", cid) for cid in ("bg", "idle", "busy", "wait"))  # conv() leaves the provider empty
        frame = render_pane("left", self.state(pinning=True, pinned_keys=pinned), 40, 30)
        self.assertIn("\x1b[31m◐ \x1b[0mShell", frame)
        self.assertIn("\x1b[31m● \x1b[0mOpen", frame)
        self.assertIn("\x1b[31m◉ \x1b[0mBusy", frame)
        self.assertIn("\x1b[31m◆ \x1b[0mAsking", frame)
        self.assertIn("\x1b[2m○ \x1b[0mClosed", frame)

    def test_a_pin_is_keyed_by_provider_so_the_same_id_of_another_provider_is_not_red(self) -> None:
        items = self.items()
        items[1] = dataclasses.replace(items[1], provider="agy")  # "idle" belongs to agy; the pin is for claude's "idle"
        frame = render_pane("left", ViewState(conversations=items, now=self.NOW, pinning=True,
                                              pinned_keys=frozenset({("claude", "idle")})), 40, 30)
        self.assertIn("\x1b[38;5;245m● \x1b[0mOpen", frame)

    def test_a_pin_on_a_closed_conversation_changes_nothing(self) -> None:
        frame = render_pane("left", self.state(pinning=True, pinned_keys=frozenset({("", "closed")})), 40, 30)
        self.assertIn("\x1b[2m○ \x1b[0mClosed", frame)

    def test_the_first_two_columns_of_a_title_line_are_the_marker_hit_zone_when_pinning(self) -> None:
        state = self.state(pinning=True)
        index = ui_mod.visible_items(state).index(self.items()[1])  # the "Open" conversation; index 0 is the New row
        title_y = ui_mod._list_header_rows(state) + 2 * index  # each conversation takes two rows, after the header
        self.assertEqual(ui_mod.hit_test(state, 40, 30, 0, title_y, pane="left"), ui_mod.Hit("item_marker", index))
        self.assertEqual(ui_mod.hit_test(state, 40, 30, 1, title_y, pane="left"), ui_mod.Hit("item_marker", index))
        self.assertEqual(ui_mod.hit_test(state, 40, 30, 2, title_y, pane="left"), ui_mod.Hit("item", index))
        self.assertEqual(ui_mod.hit_test(state, 40, 30, 0, title_y + 1, pane="left"), ui_mod.Hit("item", index))  # meta line

    def test_the_marker_is_a_plain_item_click_when_the_desk_cannot_pin(self) -> None:
        index = ui_mod.visible_items(self.state()).index(self.items()[1])
        header = ui_mod._list_header_rows(self.state())
        self.assertEqual(ui_mod.hit_test(self.state(), 40, 30, 0, header + 2 * index, pane="left"), ui_mod.Hit("item", index))
        pinning = self.state(pinning=True)
        self.assertEqual(ui_mod.hit_test(pinning, 40, 30, 0, header, pane="left"), ui_mod.Hit("item", 0))  # the New row has no pin
        body_y = ui_mod.compute_geometry(pinning, 40, 30).body_y  # the standalone screen has a top bar above the list
        self.assertEqual(ui_mod.hit_test(pinning, 40, 30, 0, body_y + header + 2 * index, pane=None), ui_mod.Hit("item", index))

    def test_the_footer_names_the_pin_key_only_in_the_sidebar_of_a_pinning_desk(self) -> None:
        self.assertIn("P Pin", strip_ansi(render_pane("left", self.state(pinning=True), 120, 16)))
        self.assertNotIn("P Pin", strip_ansi(render_pane("left", self.state(), 120, 16)))
        self.assertNotIn("P Pin", strip_ansi(render_pane("right", self.state(pinning=True), 120, 16)))


if __name__ == "__main__":
    unittest.main()
