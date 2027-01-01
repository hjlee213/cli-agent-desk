"""Conversation text search: the raw-bytes prefilter, the match on cleaned text, the background search, the list
filters, the rows of a body match, and the viewer showing the matching part. Claude and agy transcripts are written
under temporary directories; no test touches the user's history."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import search as search_mod  # noqa: E402
from cli_agent_desk.active_state import ActiveState, now_iso, read_active_state, write_active_state  # noqa: E402
from cli_agent_desk.app import App  # noqa: E402
from cli_agent_desk.data import ConversationSummary, filter_conversations  # noqa: E402
from cli_agent_desk.models import TranscriptMessage  # noqa: E402
from cli_agent_desk.providers.agy import AGY_LABELS, AgyProvider  # noqa: E402
from cli_agent_desk.providers.claude import CLAUDE_LABELS, ClaudeProvider  # noqa: E402
from cli_agent_desk.search import (  # noqa: E402
    SNIPPET_LEAD,
    SNIPPET_WIDTH,
    BodySearch,
    byte_forms,
    find_match,
    raw_may_match,
    snippet,
)
from cli_agent_desk.tmux_launcher import TmuxBridge  # noqa: E402
from cli_agent_desk.ui import (  # noqa: E402
    GRAY,
    ViewState,
    _list_header_rows,
    fit_window,
    hit_test,
    list_window,
    render_pane,
    strip_ansi,
    visible_items,
)

SID = "11111111-1111-1111-1111-111111111111"
OLD = "22222222-2222-2222-2222-222222222222"  # a long conversation: the match is older than the last 30 messages
STAMP = "2026-01-01T10:00:00Z"
WHEN = datetime(2026, 1, 1, tzinfo=timezone.utc)


def conversation(cid: str, provider: str, ws: str = "/w/one", title: str = "Title") -> ConversationSummary:
    return ConversationSummary(conversation_id=cid, title=title, preview="", step_count=1, last_modified_time=WHEN,
                               workspace_path=ws, project_id="", status="", parent_conversation_id="", provider=provider)


def user_line(text: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}, "timestamp": STAMP}


def reply_line(text: str, mid: str) -> dict:
    return {"type": "assistant", "message": {"id": mid, "role": "assistant", "content": [{"type": "text", "text": text}]},
            "timestamp": STAMP}


def write_jsonl(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")


def claude_session(root: Path, cid: str, entries: list[dict]) -> None:
    write_jsonl(root / "projects" / "proj" / f"{cid}.jsonl", entries)


def long_session(root: Path) -> None:
    """40 question/answer pairs; the answer to question 1 (message index 3 of 80) is the only one with "needle"."""
    entries: list[dict] = []
    for index in range(40):
        entries.append(user_line(f"question {index}"))
        answer = f"answer {index} has the needle" if index == 1 else f"answer {index}"
        entries.append(reply_line(answer, f"m{index}"))
    claude_session(root, OLD, entries)


class RawPrefilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "session.jsonl"

    def write_text(self, text: str) -> None:
        self.path.write_text(text, encoding="utf-8")

    def matches(self, needle: str, cancelled=lambda: False) -> bool:
        return raw_may_match(self.path, byte_forms(needle), cancelled)

    def test_ascii_needle_is_found_whatever_its_case(self) -> None:
        self.write_text('{"text": "Deploy The WIDGET"}\n')
        self.assertTrue(self.matches("widget"))
        self.assertTrue(self.matches("DEPLOY the"))
        self.assertFalse(self.matches("gadget"))

    def test_quotes_and_backslashes_are_found_as_json_stores_them(self) -> None:
        self.write_text(json.dumps({"text": 'He typed "fix it" and C:\\tmp'}) + "\n")
        self.assertTrue(self.matches('typed "fix'))  # stored as \"fix
        self.assertTrue(self.matches("c:\\tmp"))  # stored as C:\\tmp

    def test_non_ascii_is_found_as_utf8_and_as_unicode_escapes(self) -> None:
        self.write_text('{"t": "카페 café"}\n')  # Korean is stored raw, as Claude Code writes it
        self.assertTrue(self.matches("카페"))
        self.assertTrue(self.matches("café"))
        self.write_text(json.dumps({"t": "café"}) + "\n")  # the same text escaped: caf\u00e9
        self.assertTrue(self.matches("café"))
        self.assertTrue(self.matches("CAFÉ"))  # an upper-case query finds the lower-case escape
        self.assertFalse(self.matches("카페"))

    def test_a_long_query_with_many_cased_letters_is_bounded_and_still_found(self) -> None:
        query = "ÄöÜéÖüÅçÑøÆþÀáÂãÈêÌí"  # 20 cased letters: all their case spellings would be 2**20
        started = time.perf_counter()
        forms = byte_forms(query)
        self.assertLess(time.perf_counter() - started, 1.0)
        self.assertLessEqual(len(forms), 3 * search_mod.MAX_SPELLINGS)
        for text in (json.dumps({"t": f"lead {query} tail"}, ensure_ascii=False), json.dumps({"t": query})):
            with self.subTest(text=text):
                self.write_text(text + "\n")
                self.assertTrue(self.matches(query))  # the mixed case of the query is found as typed

    def test_a_needle_across_two_chunks_is_still_found(self) -> None:
        self.write_text("x" * 13 + "NEEDLE" + "y" * 13 + "\n")
        with mock.patch.object(search_mod, "CHUNK_BYTES", 16):  # the needle now straddles chunk boundaries
            self.assertTrue(self.matches("needle"))
            self.assertFalse(self.matches("absent"))

    def test_a_cancelled_or_unreadable_file_is_no_match(self) -> None:
        self.write_text("needle\n")
        self.assertFalse(self.matches("needle", cancelled=lambda: True))
        self.assertFalse(raw_may_match(Path(self._tmp.name) / "missing.jsonl", byte_forms("needle")))

    def test_byte_forms_cover_the_stored_spellings(self) -> None:
        forms = byte_forms("café")
        self.assertIn("café".encode(), forms)
        self.assertIn(b"caf\\u00e9", forms)


class MatchTests(unittest.TestCase):
    def test_only_what_was_typed_or_answered_is_searched(self) -> None:
        messages = [
            TranscriptMessage(0, "user", "alpha first", None),
            TranscriptMessage(1, "assistant", "alpha reply", None),
            TranscriptMessage(2, "tool", "alpha", None, ("Bash",)),  # tool output is never a match
        ]
        self.assertEqual(find_match(messages, "alpha"), 1)  # the newest message that matches
        self.assertIsNone(find_match(messages[2:], "alpha"))

    def test_snippet_holds_the_sentence_with_the_match_near_its_start(self) -> None:
        text = ("First sentence here. The needle sits in this sentence about many other things that go on and on "
                "for a while. Last one.")
        cut = snippet(text, "needle")
        self.assertIn("needle", cut)
        self.assertTrue(cut.startswith("…The needle"))
        self.assertLessEqual(cut.index("needle"), SNIPPET_LEAD + 1)
        self.assertLessEqual(len(cut), SNIPPET_WIDTH + 2)
        self.assertNotIn("Last one", cut)


class ProviderSearchTests(unittest.TestCase):
    """Both providers through the App's own search: sources, prefilter, match, and the result that comes back."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.claude = ClaudeProvider(claude_dir=root / "claude", state_dir=root / "state", quota_path=root / "q.json")
        brain = root / "brain"
        claude_session(root / "claude", SID, [
            user_line("Where is the parser?"),
            reply_line("The parser lives in parser.py.", "m1"),
            {"type": "assistant", "message": {"id": "m2", "role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "grep zebracrossing"}}]},
             "timestamp": STAMP},
            {"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "zebracrossing found"}]}, "timestamp": STAMP},
            {"type": "assistant", "message": {"id": "m3", "role": "assistant", "content": [
                {"type": "thinking", "thinking": "zebracrossing idea"}]}, "timestamp": STAMP},
            user_line("<system-reminder>zebracrossing note</system-reminder>hello there"),
        ])
        long_session(root / "claude")
        write_jsonl(brain / "agy-1" / ".system_generated" / "logs" / "transcript.jsonl", [
            {"type": "USER_INPUT", "step_index": 0, "content": "<USER_REQUEST>Deploy the widget</USER_REQUEST>",
             "created_at": STAMP},
            {"type": "PLANNER_RESPONSE", "step_index": 1, "content": "Widget deployed to staging.",
             "tool_calls": [{"name": "zebracrossing_tool"}], "created_at": STAMP},
            {"type": "TOOL_OUTPUT", "step_index": 2, "content": "zebracrossing in the output", "created_at": STAMP},
        ])
        patch = mock.patch.object(AgyProvider, "brain_dir", brain)
        patch.start()
        self.addCleanup(patch.stop)
        self.agy = AgyProvider()
        self.app = App(interval=15.0, fd=os.open(os.devnull, os.O_RDWR), provider=self.claude)
        self.addCleanup(os.close, self.app.fd)
        self.app.providers = {"claude": self.claude, "agy": self.agy}
        self.app.state.conversations = [conversation(SID, "claude"), conversation(OLD, "claude"),
                                        conversation("agy-1", "agy")]

    def search(self, query: str) -> dict:
        self.app.state.query = query
        self.app._start_body_search()
        self.app._search.join()
        self.app._poll_search()
        return dict(self.app.state.body_hits)

    def test_both_providers_are_searched_on_their_message_text(self) -> None:
        hits = self.search("parser")
        self.assertEqual(list(hits), [("claude", SID)])
        self.assertEqual(hits[("claude", SID)], "The parser lives in parser.py.")
        self.assertEqual(list(self.search("widget")), [("agy", "agy-1")])

    def test_tool_output_thinking_and_boilerplate_never_match(self) -> None:
        self.assertEqual(self.search("zebracrossing"), {})  # all of it is in tool, output, thinking or reminder text
        self.assertEqual(self.search("hello"), {("claude", SID): "hello there"})

    def test_a_match_older_than_the_last_thirty_messages_is_found(self) -> None:
        self.assertEqual(list(self.search("needle")), [("claude", OLD)])
        messages = self.claude.load_transcript(OLD, max_messages=None)[0]
        self.assertEqual(len(messages), 80)
        self.assertEqual(find_match(messages, "needle"), 3)

    def test_an_empty_query_runs_no_search(self) -> None:
        self.app.state.query = "   "
        self.app._start_body_search()
        self.assertFalse(self.app._search.busy)
        self.assertEqual(self.app.state.body_hits, {})


class BodySearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.claude = ClaudeProvider(claude_dir=Path(self._tmp.name), state_dir=Path(self._tmp.name), quota_path=Path(self._tmp.name) / "q.json")

    def test_a_superseded_run_never_hands_out_its_result(self) -> None:
        gate = threading.Event()
        search = BodySearch()
        search.start("alpha", [(("claude", "a"), lambda: (gate.wait(5), None)[1], lambda: [])])
        slow = search._thread
        search.start("beta", [])  # the new query supersedes the blocked run
        search.join()
        gate.set()
        slow.join(5)
        self.assertEqual(search.take(), ("beta", {}))
        self.assertIsNone(search.take())

    def test_cancel_drops_a_finished_result_and_busy_follows_the_run(self) -> None:
        search = BodySearch()
        search.start("beta", [])
        search.join()
        self.assertFalse(search.busy)
        search.cancel()
        self.assertIsNone(search.take())

    def test_a_finished_run_wakes_the_loop(self) -> None:
        woken: list[bool] = []
        search = BodySearch(lambda: woken.append(True))
        search.start("beta", [])
        search.join()
        self.assertEqual(woken, [True])

    def test_a_new_query_at_the_app_drops_the_old_matches(self) -> None:
        gate = threading.Event()
        app = App(interval=15.0, fd=os.open(os.devnull, os.O_RDWR), provider=self.claude)
        self.addCleanup(os.close, app.fd)
        with mock.patch.object(App, "_body_sources", return_value=[(("claude", "a"), lambda: (gate.wait(5), None)[1],
                                                                  lambda: [])]):
            app.state.query = "alpha"
            app._start_body_search()
            slow = app._search._thread
            app._set_query("beta")  # typing after Enter: the search for "alpha" is superseded
            gate.set()
            slow.join(5)
            app._poll_search()
        self.assertEqual(app.state.body_hits, {})
        self.assertEqual(app.state.body_query, "")
        self.assertFalse(app.state.searching)

    def test_the_wake_pipe_gets_a_byte(self) -> None:
        app = App(interval=15.0, fd=os.open(os.devnull, os.O_RDWR), provider=self.claude)
        self.addCleanup(os.close, app.fd)
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, read_end)
        self.addCleanup(os.close, write_end)
        app._wake_w = write_end
        app._wake_loop()
        self.assertEqual(os.read(read_end, 8), b"\0")


class FilterAndRowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.convs = [
            conversation("c1", "claude", ws="/w/one", title="Alpha"),
            conversation("a1", "agy", ws="/w/two", title="Beta"),
            conversation("c2", "claude", ws="/w/one", title="needle title"),
            conversation("c3", "claude", ws="/w/one", title="Nothing"),
        ]
        self.body = {("claude", "c1"): "a sentence with the needle", ("agy", "a1"): "needle in agy"}

    def ids(self, **kwargs) -> list[str]:
        return [conv.conversation_id for conv in filter_conversations(self.convs, query="needle", body_matches=self.body.keys(),
                                                                       **kwargs)]

    def test_body_matches_join_the_title_matches_in_list_order(self) -> None:
        self.assertEqual(self.ids(), ["c1", "a1", "c2"])
        self.assertEqual(filter_conversations(self.convs, query="needle"), [self.convs[2]])

    def test_the_provider_and_workspace_filters_apply_to_body_matches(self) -> None:
        self.assertEqual(self.ids(providers=("agy",)), ["a1"])
        self.assertEqual(self.ids(providers=("claude",)), ["c1", "c2"])
        self.assertEqual(self.ids(workspace="/w/one"), ["c1", "c2"])
        self.assertEqual(self.ids(workspace="/w/two", providers=("claude",)), [])

    def test_the_list_shows_a_body_match_with_its_sentence_on_a_third_row(self) -> None:
        state = ViewState(conversations=self.convs[:2], query="needle", body_hits={("agy", "a1"): "needle in agy"},
                          body_query="needle")
        self.assertEqual([item and item.conversation_id for item in visible_items(state)], [None, "a1"])
        frame = render_pane("left", state, 40, 20)
        self.assertIn("needle in agy", frame)
        # New row: rows 4-5; Beta: title 6, sentence 7, info 8. Row 9 is below the list.
        header = _list_header_rows(state)
        self.assertEqual(hit_test(state, 40, 20, 5, header + 2, pane="left").index, 1)
        self.assertEqual(hit_test(state, 40, 20, 5, header + 3, pane="left").index, 1)
        self.assertEqual(hit_test(state, 40, 20, 5, header + 3, pane="left").kind, "item")
        self.assertEqual(hit_test(state, 40, 20, 5, header + 4, pane="left").index, 1)
        self.assertEqual(hit_test(state, 40, 20, 5, header + 5, pane="left").kind, "list_blank")

    def test_a_body_match_row_order_is_title_sentence_info(self) -> None:
        state = ViewState(conversations=self.convs[:2], query="needle", body_hits={("agy", "a1"): "needle in agy"},
                          body_query="needle")
        lines = [strip_ansi(line) for line in render_pane("left", state, 40, 20).split("\n")]
        title = next(i for i, line in enumerate(lines) if "Beta" in line)
        self.assertIn("needle in agy", lines[title + 1])  # the sentence follows the title, before the info line
        self.assertIn("·", lines[title + 2])  # the info line: age and workspace

    def test_a_body_match_sentence_is_gray_and_has_no_provider_glyph(self) -> None:
        state = ViewState(conversations=self.convs[:2], query="needle", body_hits={("agy", "a1"): "needle in agy"},
                          body_query="needle", desk_providers=("claude", "agy"),
                          provider_labels={"claude": CLAUDE_LABELS, "agy": AGY_LABELS})
        lines = render_pane("left", state, 40, 20).split("\n")
        title = next(i for i, line in enumerate(lines) if "Beta" in strip_ansi(line))
        sentence, info = lines[title + 1], lines[title + 2]
        self.assertIn(GRAY, sentence)
        self.assertNotIn(AGY_LABELS.glyph, strip_ansi(sentence))
        self.assertIn(AGY_LABELS.glyph, strip_ansi(info))

    def test_a_search_in_progress_says_so(self) -> None:
        state = ViewState(conversations=self.convs, query="nee", search_mode=True, searching=True)
        self.assertIn("searching", render_pane("left", state, 40, 20))

    def test_fit_window_is_list_window_when_every_item_has_two_rows(self) -> None:
        for total in range(1, 10):
            for room in range(1, 12):
                for offset in range(total + 2):
                    for selected in range(total):
                        visible = max(1, room // 2)
                        self.assertEqual(fit_window([2] * total, selected, offset, room, True),
                                         list_window(selected, offset, visible, total))
                        self.assertEqual(fit_window([2] * total, selected, offset, room, False),
                                         min(max(0, offset), max(0, total - visible)))

    def test_fit_window_keeps_the_selection_on_screen_with_mixed_heights(self) -> None:
        heights = [2, 3, 2, 3, 2]
        start = fit_window(heights, 3, 0, 5, True)
        self.assertEqual(start, 2)
        self.assertLessEqual(sum(heights[start:4]), 5)


class ViewerTests(unittest.TestCase):
    """The viewer (centre pane) reads the query the sidebar left in the state file and shows the matching part first."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.claude = ClaudeProvider(claude_dir=root / "claude", state_dir=root / "state", quota_path=root / "q.json")
        long_session(root / "claude")
        self.state_path = root / "active.json"
        self.write_state(query="needle")
        patch = mock.patch.object(app_mod, "reload_state",
                                  side_effect=lambda state, provider=None, providers=None:
                                  setattr(state, "conversations", [conversation(OLD, "claude")]))
        patch.start()
        self.addCleanup(patch.stop)
        self.app = App(interval=15.0, fd=os.open(os.devnull, os.O_RDWR), mode="center", provider=self.claude,
                       state_path=self.state_path, pins_file=root / "pins.json")
        self.addCleanup(os.close, self.app.fd)

    def write_state(self, query: str = "") -> None:
        write_active_state(ActiveState(OLD, "/w/one", "Title", now_iso(), (), provider="claude", query=query),
                           self.state_path)
        stamp = int(self.state_path.stat().st_mtime_ns) + 10 ** 9  # a later mtime, so the viewer re-reads the file
        os.utime(self.state_path, ns=(stamp, stamp))

    def frame(self) -> str:
        return render_pane("center", self.app.state, 60, 20)

    def test_the_matching_message_is_shown_first_even_though_it_is_old(self) -> None:
        self.app._sync()
        self.assertEqual(self.app.state.transcript_anchor, 3)
        frame = self.frame()
        self.assertIn("answer 1 has the needle", frame)
        self.assertNotIn("answer 39", frame)  # the view starts at the match, not at the newest message
        self.assertIsNone(self.app.state.transcript_anchor)  # consumed by the render

    def test_without_a_query_the_viewer_shows_its_normal_last_messages(self) -> None:
        self.write_state(query="")
        self.app._sync()
        self.assertIsNone(self.app.state.transcript_anchor)
        frame = self.frame()
        self.assertIn("answer 39", frame)
        self.assertNotIn("needle", frame)  # older than the last 30 messages, as before

    def test_the_same_conversation_with_another_query_is_positioned_again(self) -> None:
        self.app._sync()
        self.frame()
        self.write_state(query="question 0")
        self.app._sync()
        self.assertEqual(self.app.state.transcript_anchor, 0)
        frame = self.frame()
        self.assertIn("question 0", frame)
        self.assertNotIn("answer 39", frame)

    def test_clearing_the_search_returns_the_viewer_to_normal(self) -> None:
        self.app._sync()
        self.frame()
        self.write_state(query="")
        self.app._sync()
        self.assertIsNone(self.app.state.transcript_anchor)
        self.assertIn("answer 39", self.frame())

    def test_the_standalone_centre_positions_a_body_match_the_same_way(self) -> None:
        app = App(interval=15.0, fd=os.open(os.devnull, os.O_RDWR), provider=self.claude)
        self.addCleanup(os.close, app.fd)
        app.state.conversations = [conversation(OLD, "claude")]
        app.state.query = ""
        app.state.body_query = "needle"
        app.state.body_hits = {("claude", OLD): "answer 1 has the needle"}
        app.state.selected = 1
        app._sync()
        self.assertEqual(app.state.transcript_anchor, 3)


class StateFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = Path(self._tmp.name) / "active.json"
        self.claude = ClaudeProvider(claude_dir=Path(self._tmp.name), state_dir=Path(self._tmp.name), quota_path=Path(self._tmp.name) / "q.json")

    def test_the_query_round_trips_and_an_empty_one_is_left_out_of_the_file(self) -> None:
        write_active_state(ActiveState(SID, "/w", "t", now_iso(), (), provider="claude", query="needle"), self.state_path)
        self.assertEqual(read_active_state(self.state_path).query, "needle")
        write_active_state(ActiveState(SID, "/w", "t", now_iso(), (), provider="claude"), self.state_path)
        self.assertNotIn("query", self.state_path.read_text(encoding="utf-8"))  # the file reads as it did before
        self.assertEqual(read_active_state(self.state_path).query, "")

    def test_the_sidebar_writes_the_query_for_the_conversation_it_shows(self) -> None:
        write_active_state(ActiveState(SID, "/w", "t", now_iso(), (), provider="claude"), self.state_path)
        bridge = TmuxBridge(tmux=object(), state_path=self.state_path, center_pane="", provider=self.claude)
        app = App(interval=15.0, fd=os.open(os.devnull, os.O_RDWR), mode="left", bridge=bridge, state_path=self.state_path,
                  pins_file=Path(self._tmp.name) / "pins.json", provider=self.claude)
        self.addCleanup(os.close, app.fd)
        app.state.body_query = "needle"
        app.state.body_hits = {("claude", SID): "a sentence with the needle"}
        app._publish_query()
        self.assertEqual(read_active_state(self.state_path).query, "needle")
        self.assertEqual(bridge.query, "needle")
        bridge._write_active(SID, "/w", "t", [], self.claude)  # a later switch keeps the query
        self.assertEqual(read_active_state(self.state_path).query, "needle")
        app._drop_body_search()  # Esc: the viewer returns to normal
        self.assertEqual(read_active_state(self.state_path).query, "")
        self.assertEqual(bridge.query, "")

    def test_a_switch_carries_the_query_only_for_a_matched_conversation(self) -> None:
        bridge = TmuxBridge(tmux=object(), state_path=self.state_path, center_pane="", provider=self.claude)
        app = App(interval=15.0, fd=os.open(os.devnull, os.O_RDWR), mode="left", bridge=bridge, state_path=self.state_path,
                  pins_file=Path(self._tmp.name) / "pins.json", provider=self.claude)
        self.addCleanup(os.close, app.fd)
        app.state.body_query = "needle"
        app.state.body_hits = {("claude", SID): "a sentence with the needle"}
        app._set_bridge_query(conversation(SID, "claude"))
        self.assertEqual(bridge.query, "needle")
        app._set_bridge_query(conversation(OLD, "claude"))  # not a match: no query travels with it
        self.assertEqual(bridge.query, "")
        app._set_bridge_query(conversation(SID, "claude"))
        app._set_bridge_query(None)  # a new session
        self.assertEqual(bridge.query, "")


if __name__ == "__main__":
    unittest.main()
