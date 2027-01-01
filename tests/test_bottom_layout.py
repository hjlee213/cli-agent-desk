"""Bottom layout (desk-cli): sizing, the strip's rendering and hit-testing, and the tmux commands that build it."""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.data import ContextStats, QuotaInfo  # noqa: E402
from cli_agent_desk.desk import DESK_CLI_TMUX, LAYOUT_BOTTOM, LAYOUT_COLUMNS, desk_cli_profile, single_desk  # noqa: E402
from cli_agent_desk.layout_store import SavedLayout  # noqa: E402
from cli_agent_desk.models import ConversationSummary  # noqa: E402
from cli_agent_desk.providers import get_provider  # noqa: E402
from cli_agent_desk.providers.agy import AGY_LABELS  # noqa: E402
from cli_agent_desk.providers.claude import CLAUDE_LABELS  # noqa: E402
from cli_agent_desk.ui import ViewState, compute_geometry, display_width, hit_test, render_pane  # noqa: E402

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def _strip(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text)


def _strip_state(*, pinned: bool = True, layout: str = LAYOUT_BOTTOM) -> ViewState:
    """A desk-cli view: a running Claude conversation in the centre, Claude and agy quota."""
    state = ViewState(
        labels=CLAUDE_LABELS, bin_name="desk-cli", new_provider="claude",
        desk_providers=("claude", "agy"), provider_labels={"claude": CLAUDE_LABELS, "agy": AGY_LABELS},
        quotas={
            "claude": QuotaInfo(None, 71.0, 40.0, NOW - timedelta(minutes=3)),
            "agy": QuotaInfo(None, 90.0, 88.0, NOW - timedelta(minutes=40)),
        },
        pinning=True, layout=layout, now=NOW,
    )
    if pinned:
        state.pinned = ConversationSummary(
            conversation_id="abcdef12-3456", title="하단 패널 계획", preview="", step_count=12,
            last_modified_time=NOW - timedelta(minutes=2), workspace_path="/w/claude-tui", project_id="",
            status="RUNNING", parent_conversation_id="", provider="claude", is_alive=True,
        )
        state.transcript = ([], ContextStats(
            conversation_id="abcdef12-3456", model="claude-opus-4-5", input_tokens=12000, cache_read_tokens=40000,
            output_tokens=3400, context_tokens=64000, estimated_window=200000, usage_pct=32.0,
            last_turn_at=NOW - timedelta(minutes=3), has_data=True,
        ))
    return state


class BottomSizingTests(unittest.TestCase):
    def test_every_desk_is_bottom_by_default_and_columns_stay_a_choice(self) -> None:
        self.assertEqual(desk_cli_profile(which=lambda name: "/bin/x").layout, LAYOUT_BOTTOM)
        self.assertEqual(single_desk(get_provider("claude")).layout, LAYOUT_BOTTOM)
        self.assertEqual(single_desk(get_provider("agy")).layout, LAYOUT_BOTTOM)
        self.assertEqual(single_desk(get_provider("agy"), layout=LAYOUT_COLUMNS).layout, LAYOUT_COLUMNS)

    def test_sidebar_default_is_wider_than_in_the_columns_layout(self) -> None:
        self.assertEqual(tl.bottom_layout_widths(120), (36, 83))
        self.assertGreater(tl.bottom_layout_widths(120)[0], tl.layout_widths(120)[0])

    def test_saved_sidebar_width_replaces_the_default_and_the_centre_keeps_its_minimum(self) -> None:
        self.assertEqual(tl.bottom_layout_widths(120, SavedLayout(left_width=40)), (40, 79))
        self.assertEqual(tl.bottom_layout_widths(120, SavedLayout(left_width=200)), (99, 20))
        self.assertEqual(tl.bottom_layout_widths(120, SavedLayout(right_width=30)), (36, 83))  # columns' right width is ignored

    def test_too_narrow_for_two_panes_is_an_error(self) -> None:
        with self.assertRaises(ValueError):
            tl.bottom_layout_widths(tl.BOTTOM_MIN_COLUMNS - 1)
        self.assertEqual(tl.bottom_layout_widths(tl.BOTTOM_MIN_COLUMNS)[1], tl.CENTER_MIN)

    def test_bottom_height_is_two_rows_unless_the_window_is_short(self) -> None:
        self.assertEqual(tl.bottom_height(35, 120), 2)
        self.assertEqual(tl.bottom_height(35, 160), 1)  # wide enough for one row
        self.assertEqual(tl.bottom_height(16, 120), 2)
        self.assertEqual(tl.bottom_height(15, 120), 1)  # a touch keyboard has shrunk the window


class BottomStripRenderTests(unittest.TestCase):
    def render(self, cols: int, rows: int, state: ViewState | None = None) -> list[str]:
        frame = render_pane("right", _strip_state() if state is None else state, cols, rows)
        return [_strip(line) for line in frame.split("\n")]

    def test_two_rows_hold_the_conversation_then_every_provider_quota(self) -> None:
        conversation, quota = self.render(120, 2)
        for text in ("claude-opus-4-5", "RUNNING", "ctx", "32%", "3m ago", "64.0k/200.0k", "in 12.0k out 3.4k", "[▼]"):
            self.assertIn(text, conversation)
        for text in ("claude", "5h 71%", "wk 40%", "3m ago", "agy", "5h 90%", "wk 88%", "40m ago"):
            self.assertIn(text, quota)

    def test_every_row_is_exactly_the_pane_width(self) -> None:
        for cols in (120, 80, 50, 30):
            for line in self.render(cols, 2):
                self.assertEqual(display_width(line), cols, (cols, line))

    def test_narrow_pane_drops_items_from_the_end(self) -> None:
        conversation, quota = self.render(50, 2)
        self.assertIn("ctx", conversation)
        self.assertNotIn("3m ago", conversation)  # the age goes before the context does
        self.assertNotIn("in 12.0k", conversation)
        self.assertIn("✻ 5h 71%", quota)  # names and ages go before a provider does
        self.assertIn("⋂ 5h 90%", quota)

    def test_very_narrow_pane_still_shows_the_start_of_the_quota_row(self) -> None:
        conversation, quota = self.render(30, 2)
        self.assertIn("claude-opus-4-5", conversation)
        self.assertIn("✻ 5h 71%", quota)

    def test_token_detail_is_left_out_of_a_narrow_pane(self) -> None:
        conversation, _quota = self.render(90, 2)
        self.assertNotIn("64.0k/200.0k", conversation)
        self.assertNotIn("in 12.0k", conversation)

    def test_short_window_puts_both_in_one_row_and_leaves_out_the_token_detail(self) -> None:
        (line,) = self.render(120, 1)
        self.assertIn("RUNNING", line)
        self.assertIn("✻ 5h 71%", line)
        self.assertIn("⋂ 5h 90%", line)
        self.assertNotIn("in 12.0k", line)

    def test_wide_window_shows_everything_in_one_row(self) -> None:
        (line,) = self.render(190, 1)
        for part in ("RUNNING", "64.0k/200.0k", "in 12.0k", "✻ claude 5h 71%", "⋂ agy 5h 90%", "40m ago"):
            self.assertIn(part, line)
        self.assertEqual(display_width(line), 190)

    def test_no_conversation_shows_a_placeholder_and_the_quota(self) -> None:
        conversation, quota = self.render(80, 2, _strip_state(pinned=False))
        self.assertIn("No conversation", conversation)
        self.assertIn("agy", quota)

    def test_quota_without_a_reading_says_so(self) -> None:
        state = _strip_state()
        state.quotas = {"claude": None, "agy": QuotaInfo(None, 90.0, None, None)}
        state.quota_hints = {"claude": "not set up (see README)"}
        _conversation, quota = self.render(120, 2, state)
        self.assertIn("claude not set up", quota)
        self.assertIn("agy 5h 90%", quota)
        self.assertNotIn("wk", quota.split("agy")[1])  # no weekly figure when there is none

    def test_no_mascot_and_no_context_panel_title(self) -> None:
        text = "\n".join(self.render(120, 2))
        self.assertNotIn("Context Monitor", text)
        self.assertNotIn("Quota (", text)
        self.assertNotIn("Context usage", text)

    def test_strip_has_no_key_footer(self) -> None:
        bottom = compute_geometry(_strip_state(), 120, 2, pane="right")
        self.assertEqual(bottom.footer, [])
        self.assertEqual(bottom.body_h, 2)
        columns = compute_geometry(_strip_state(layout=LAYOUT_COLUMNS), 120, 2, pane="right")
        self.assertTrue(columns.footer)

    def test_collapse_pill_is_at_the_right_end_of_the_first_row(self) -> None:
        state = _strip_state()
        self.assertEqual(hit_test(state, 120, 2, 119, 0, pane="right").kind, "collapse_right")
        self.assertEqual(hit_test(state, 120, 2, 10, 0, pane="right").kind, "right")

    def test_columns_layout_still_renders_the_context_panel(self) -> None:
        frame = render_pane("right", _strip_state(layout=LAYOUT_COLUMNS), 120, 35)
        self.assertIn("Context Monitor", _strip(frame))


    def test_a_notice_takes_the_quota_row_and_the_conversation_stays(self) -> None:
        state = _strip_state()
        state.message = "quota refresh failed: claude"
        conversation, notice = self.render(120, 2, state)
        self.assertIn("claude-opus-4-5", conversation)
        self.assertIn("quota refresh failed: claude", notice)
        self.assertNotIn("5h 71%", notice)

    def test_a_notice_fits_a_narrow_strip_in_either_height(self) -> None:
        state = _strip_state()
        state.message = "quota refresh failed: claude"
        two_rows = self.render(40, 2, state)
        self.assertIn("quota refresh failed: claude", two_rows[1])
        for line in two_rows:
            self.assertEqual(display_width(line), 40, line)
        one_row = self.render(40, 1, state)
        self.assertIn("quota refresh failed: claude", one_row[0])
        self.assertEqual(display_width(one_row[0]), 40)

    def test_a_one_row_notice_hides_only_the_quota(self) -> None:
        plain = self.render(220, 1)[0]
        state = _strip_state()
        state.message = "refreshing quota…"
        noticed = self.render(220, 1, state)[0]
        self.assertIn(plain.split("│")[0].strip(), noticed)  # the conversation's first part is still there
        self.assertIn("ctx", noticed)
        self.assertIn("refreshing quota…", noticed)
        self.assertNotIn("5h", noticed.split("refreshing quota…")[1])

    def test_without_a_notice_the_quota_row_is_back(self) -> None:
        state = _strip_state()
        state.message = ""
        _conversation, quota = self.render(120, 2, state)
        self.assertIn("5h 71%", quota)


class BottomStripQuotaClickTests(unittest.TestCase):
    """The one-row strip: a click on its quota part refreshes, as a click on the quota row of the two-row strip does."""

    def line(self, state: ViewState, width: int) -> str:
        return _strip(render_pane("right", state, width, 1))

    def kind(self, state: ViewState, width: int, x: int, rows: int = 1, y: int = 0) -> str:
        return hit_test(state, width, rows, x, y, pane="right").kind

    def test_a_click_on_the_quota_of_a_one_row_strip_refreshes_in_the_wide_and_the_narrow_form(self) -> None:
        for width in (200, 120):
            state = _strip_state()
            text = self.line(state, width)
            self.assertIn("5h", text, width)
            self.assertEqual(self.kind(state, width, text.index("5h")), "right_refresh", width)
            self.assertEqual(self.kind(state, width, text.index("wk")), "right_refresh", width)

    def test_clicks_elsewhere_on_the_one_row_strip_keep_their_meaning(self) -> None:
        state = _strip_state()
        self.assertEqual(self.kind(state, 200, 0), "right")  # the conversation part
        text = self.line(state, 200)
        self.assertEqual(self.kind(state, 200, text.index("│")), "right")  # the separator between the two parts

    def test_a_notice_in_place_of_the_quota_is_not_a_refresh(self) -> None:
        state = _strip_state()
        state.message = "refreshing quota…"
        text = self.line(state, 200)
        self.assertEqual(self.kind(state, 200, text.index("refreshing")), "right")

    def test_the_two_row_strip_keeps_its_quota_row_click(self) -> None:
        state = _strip_state()
        self.assertEqual(self.kind(state, 200, 5, rows=2, y=1), "right_refresh")
        self.assertEqual(self.kind(state, 200, 5, rows=2, y=0), "right")


class BottomLayoutCommandTests(unittest.TestCase):
    """What ``create_workspace`` asks tmux for, with a runner that only records the commands."""

    class Recorder:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []
            self._ids = iter(["%0", "%1", "%2", "%3", "%4"])

        def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
            self.calls.append(argv[3:])
            if argv[3:4] == ["display-message"]:
                return subprocess.CompletedProcess(argv, 0, "@0\n", "")
            stdout = next(self._ids) + "\n" if "-P" in argv else ""
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        def commands(self, name: str) -> list[list[str]]:
            return [call for call in self.calls if call[:1] == [name]]

    def build(self, profile) -> "BottomLayoutCommandTests.Recorder":
        recorder = self.Recorder()
        with tempfile.TemporaryDirectory() as tmp:
            tmux = tl.Tmux(runner=recorder, names=DESK_CLI_TMUX)
            tl.create_workspace(tmux, 120, 35, None, tmp, Path(tmp) / "active.json", 15, profile=profile, viewer=True)
        return recorder

    def test_bottom_split_is_a_full_width_strip_two_rows_high(self) -> None:
        recorder = self.build(desk_cli_profile(which=lambda name: "/bin/x"))
        splits = recorder.commands("split-window")
        self.assertEqual(len(splits), 2)  # the centre beside the sidebar, then the strip under them
        self.assertIn("-f", splits[1])
        self.assertIn("-v", splits[1])
        self.assertEqual(splits[1][splits[1].index("-l") + 1], "2")
        self.assertIn(["set-option", "-t", "desk-cli", "@desk_cli_layout", "bottom"], recorder.calls)

    def test_columns_desk_issues_the_same_split_as_before_and_writes_no_layout_option(self) -> None:
        recorder = self.build(None)
        splits = recorder.commands("split-window")
        self.assertEqual(len(splits), 2)
        self.assertTrue(all("-h" in split and "-f" not in split for split in splits))
        self.assertFalse(any("@agy_layout" in call for call in recorder.calls))


if __name__ == "__main__":
    unittest.main()
