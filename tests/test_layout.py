"""Tests for the shared geometry, mouse hit-testing, the dropdown, and the tmux pane renderers."""

from __future__ import annotations

import re
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk.data import ALL_WORKSPACES, ContextStats, QuotaInfo, TranscriptMessage  # noqa: E402
from cli_agent_desk.providers.agy import AGY_LABELS  # noqa: E402
from cli_agent_desk.providers.claude import CLAUDE_LABELS  # noqa: E402
from cli_agent_desk.ui import (  # noqa: E402
    BUTTON_ROW,
    ViewState,
    _list_header_rows,
    compute_geometry,
    display_width,
    hit_test,
    render_pane,
    render_screen,
    strip_ansi,
)
from helpers import RUNNING, conv, palette_violations  # noqa: E402

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
ANSI_SGR = re.compile(r"\x1b\[[0-9;]*m")


def state(**overrides) -> ViewState:
    conversations = [
        conv("aaaa1111", "/w/one", title="Building Agy TUI Launcher", status=RUNNING),
        conv("bbbb2222", "/w/two", title="한글 제목이 아주 길어서 잘려야 하는 제목"),
        conv("cccc3333", "/w/three", title="CJK 漢字テスト"),
    ]
    stats = ContextStats(
        conversation_id="aaaa1111",
        model="gemini-4-hydrogen-high",
        input_tokens=5000,
        cache_read_tokens=1000,
        output_tokens=200,
        context_tokens=6000,
        estimated_window=1_000_000,
        usage_pct=0.6,
        last_turn_at=NOW,
        has_data=True,
    )
    base = dict(
        conversations=conversations,
        workspaces=[ALL_WORKSPACES, "/w/one", "/w/two", "/w/three"],
        selected=1,
        transcript=([TranscriptMessage(0, "user", "hello 한글 " * 12, NOW)], stats),
        quota=QuotaInfo("Gemini", 80.0, 40.0, NOW),
        refresh_in=7,
        now=NOW,
    )
    base.update(overrides)
    return ViewState(**base)


def screen_row(state: ViewState, local_row: int, rows: int = 35) -> int:
    """Screen row of a row inside the list panel in a full-screen frame, where the panel starts under the top bar."""
    return compute_geometry(state, 120, rows).body_y + local_row


def assert_fits(test: unittest.TestCase, frame: str, cols: int, rows: int) -> None:
    lines = frame.split("\n")
    test.assertLessEqual(len(lines), rows, f"{cols}x{rows}: {len(lines)} lines")
    for number, line in enumerate(lines):
        width = display_width(line)
        test.assertLessEqual(width, cols, f"{cols}x{rows} line {number} is {width} wide: {strip_ansi(line)!r}")


class GeometryTests(unittest.TestCase):
    def test_three_column_regions_cover_the_full_width(self) -> None:
        geo = compute_geometry(state(), 120, 35)
        self.assertEqual(geo.top_h, 1)
        self.assertEqual(geo.body_y, 1)
        self.assertEqual(geo.columns, [("list", 0, 33), ("center", 34, 52), ("right", 87, 33)])
        self.assertEqual(sum(w for _n, _x, w in geo.columns) + 2, 120)
        self.assertEqual(geo.body_h + len(geo.footer) + 1, 35)

    def test_two_and_one_column_modes(self) -> None:
        two = compute_geometry(state(), 70, 24)
        self.assertEqual([name for name, _x, _w in two.columns], ["list", "center"])
        one = compute_geometry(state(focus="right"), 40, 20)
        self.assertEqual(one.columns, [("right", 0, 40)])

    def test_pane_geometry_is_a_single_full_height_column(self) -> None:
        left = compute_geometry(state(), 32, 30, pane="left")
        self.assertEqual(left.top_h, 0)
        self.assertEqual(left.columns, [("list", 0, 32)])
        self.assertEqual(left.body_h + len(left.footer), 30)
        right = compute_geometry(state(), 28, 24, pane="right")
        self.assertEqual(right.columns, [("right", 0, 28)])


class HitTestTests(unittest.TestCase):
    def test_top_bar_and_footer(self) -> None:
        s = state()
        self.assertEqual(hit_test(s, 120, 35, 10, 0).kind, "top")
        self.assertEqual(hit_test(s, 120, 35, 10, 34).kind, "footer")

    def test_column_hits_and_separators(self) -> None:
        s = state()
        self.assertEqual(hit_test(s, 120, 35, 0, screen_row(s, BUTTON_ROW)).kind, "button")
        self.assertEqual(hit_test(s, 120, 35, 33, 5).kind, "outside")  # separator column
        self.assertEqual(hit_test(s, 120, 35, 40, 5).kind, "center")
        self.assertEqual(hit_test(s, 120, 35, 100, 5).kind, "right")
        self.assertEqual(hit_test(s, 120, 35, 100, 2).kind, "right_refresh")

    def test_list_items_map_through_offset_and_two_row_items(self) -> None:
        s = state()
        s.list_offset = 0
        header = _list_header_rows(s)
        self.assertEqual(hit_test(s, 120, 35, 2, screen_row(s, header - 1)).kind, "list_header")  # the rule is the last header row
        item0 = hit_test(s, 120, 35, 2, screen_row(s, header))  # first item row -> item 0 ("+ New Conversation")
        self.assertEqual((item0.kind, item0.index), ("item", 0))
        self.assertEqual(hit_test(s, 120, 35, 2, screen_row(s, header + 1)).index, 0)  # item 0 spans two rows
        item1 = hit_test(s, 120, 35, 2, screen_row(s, header + 2))  # next item starts two rows lower
        self.assertEqual((item1.kind, item1.index), ("item", 1))
        far = hit_test(s, 120, 35, 2, 30)
        self.assertEqual(far.kind, "list_blank")

    def test_item_hits_use_the_scroll_offset_from_last_render(self) -> None:
        s = state(selected=3)
        render_screen(s, 120, 35)  # sets list_offset so item 3 is visible
        offset = s.list_offset
        target_row = screen_row(s, _list_header_rows(s) + 2 * (3 - offset))
        hit = hit_test(s, 120, 35, 2, target_row)
        self.assertEqual((hit.kind, hit.index), ("item", 3))

    def test_pane_hits_use_pane_coordinates(self) -> None:
        s = state()
        self.assertEqual(hit_test(s, 28, 24, 3, BUTTON_ROW, pane="left").kind, "button")
        self.assertEqual(hit_test(s, 28, 24, 3, _list_header_rows(s), pane="left").kind, "item")
        self.assertEqual(hit_test(s, 28, 24, 3, 1, pane="right").kind, "right_refresh")
        self.assertEqual(hit_test(s, 28, 24, 3, 5, pane="right").kind, "right")

    def test_dropdown_hits(self) -> None:
        s = state(dropdown_open=True, dropdown_cursor=1)
        render_screen(s, 120, 35)
        self.assertEqual(hit_test(s, 120, 35, 2, screen_row(s, BUTTON_ROW)).kind, "button")  # the button row toggles
        self.assertEqual(hit_test(s, 120, 35, 2, screen_row(s, BUTTON_ROW + 1)).kind, "dropdown_edge")  # top border
        # Rows from B+2: the full-path toggle, the search row, ALL, one, two, three, add; the bottom border is B+9.
        self.assertEqual(hit_test(s, 120, 35, 2, screen_row(s, BUTTON_ROW + 3)).kind, "dropdown_search")
        for offset, index in [(2, 0), (4, 1), (5, 2), (6, 3)]:
            option = hit_test(s, 120, 35, 2, screen_row(s, BUTTON_ROW + offset))
            self.assertEqual((option.kind, option.index), ("dropdown", index))
        self.assertEqual(hit_test(s, 120, 35, 2, screen_row(s, BUTTON_ROW + 9)).kind, "dropdown_edge")
        self.assertEqual(hit_test(s, 120, 35, 2, screen_row(s, BUTTON_ROW + 10)).kind, "list_header")  # the rule: the list is below the box
        self.assertEqual(hit_test(s, 120, 35, 40, 3).kind, "center")  # hits go to the centre while open


class DropdownRenderTests(unittest.TestCase):
    def test_dropdown_box_and_cursor_highlight(self) -> None:
        s = state(dropdown_open=True, dropdown_cursor=2)
        frame = render_screen(s, 120, 35)
        plain = strip_ansi(frame)
        self.assertIn("┌", plain)
        self.assertIn("└", plain)
        self.assertIn("ALL workspaces", plain)
        self.assertIn("two", plain)
        highlighted = [line for line in frame.split("\n") if "\x1b[7;" in line or "\x1b[7m" in line]
        self.assertTrue(highlighted)
        self.assertIn("Enter Apply", plain)

    def test_dropdown_scrolls_when_many_workspaces(self) -> None:
        many = [ALL_WORKSPACES] + [f"/w/proj{i:02d}" for i in range(30)]
        s = state(workspaces=many, dropdown_open=True, dropdown_cursor=26)
        render_screen(s, 120, 20)
        self.assertGreater(s.dropdown_offset, 0)
        self.assertLessEqual(s.dropdown_offset, 26)
        # Row 0 is the full-path toggle, 1 is ALL, so index 26 is proj24.
        self.assertIn("proj24", strip_ansi(render_screen(s, 120, 20)))

    def test_dropdown_fits_narrow_and_small_frames(self) -> None:
        s = state(dropdown_open=True, dropdown_cursor=1)
        for cols, rows in [(32, 30), (28, 24), (24, 10), (95, 28)]:
            with self.subTest(cols=cols, rows=rows):
                assert_fits(self, render_pane("left", s, cols, rows), cols, rows)


class PaneRendererTests(unittest.TestCase):
    SIZES = [(32, 30), (28, 24), (24, 10), (20, 6), (12, 4), (1, 1)]

    def test_left_pane_fits_exact_geometry(self) -> None:
        for cols, rows in self.SIZES:
            with self.subTest(cols=cols, rows=rows):
                frame = render_pane("left", state(), cols, rows)
                assert_fits(self, frame, cols, rows)
                self.assertEqual(len(frame.split("\n")), rows)

    def test_right_pane_fits_exact_geometry(self) -> None:
        for cols, rows in self.SIZES:
            with self.subTest(cols=cols, rows=rows):
                pinned = state(pinned=conv("aaaa1111", "/w/one", title="Pinned 한글 제목", status=RUNNING))
                frame = render_pane("right", pinned, cols, rows)
                assert_fits(self, frame, cols, rows)
                self.assertEqual(len(frame.split("\n")), rows)

    def test_right_pane_shows_pinned_stats_and_waiting_note(self) -> None:
        pinned = state(pinned=conv("aaaa1111", "/w/one", title="Pinned"))
        plain = strip_ansi(render_pane("right", pinned, 28, 24))
        self.assertIn("Context usage", plain)
        self.assertIn("Refresh in 7s [r]", plain)
        waiting = state(pinned=None, pinned_note="Waiting for a new conversation…")
        self.assertIn("Waiting for", strip_ansi(render_pane("right", waiting, 28, 24)))

    def test_pane_frames_do_not_contain_standalone_top_bar(self) -> None:
        self.assertNotIn("auto-refresh", strip_ansi(render_pane("left", state(), 32, 30)))

    def test_pane_sgr_codes_are_standard(self) -> None:
        for labels in (CLAUDE_LABELS, AGY_LABELS):
            for rows in (24, 30):  # 30 rows leaves room for the mascot, so its codes are checked too
                with self.subTest(provider=labels.provider, rows=rows):
                    frame = render_pane("right", state(pinned=conv("x", "/w", title="t"), labels=labels), 28, rows)
                    for code in ANSI_SGR.findall(frame):
                        # The provider accent and its mascot blocks are the only 256-colour codes allowed.
                        self.assertEqual(palette_violations(code, labels), [], code)

    def test_mouse_status_in_footer_and_top_bar(self) -> None:
        on = strip_ansi(render_screen(state(mouse_enabled=True), 120, 35))
        off = strip_ansi(render_screen(state(mouse_enabled=False), 120, 35))
        self.assertIn("mouse: on", on)
        self.assertIn("mouse: off", off)


if __name__ == "__main__":
    unittest.main()
