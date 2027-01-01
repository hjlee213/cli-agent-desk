"""Tests for the read-only data layer: SQLite summaries, transcripts, quota, workspaces."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import data  # noqa: E402
from cli_agent_desk.providers import agy as agy_provider  # noqa: E402
from cli_agent_desk.data import (  # noqa: E402
    ALL_WORKSPACES,
    agy_env,
    clean_user_text,
    decode_workspace,
    discover_workspaces,
    filter_conversations,
    is_termux,
    load_conversations,
    load_quota,
    load_transcript,
    parse_time,
)

SCHEMA = """
CREATE TABLE conversation_summaries (
    conversation_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    preview TEXT NOT NULL DEFAULT '',
    step_count INTEGER NOT NULL DEFAULT 0,
    last_modified_time DATETIME NOT NULL,
    workspace_uris TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '',
    project_id TEXT NOT NULL DEFAULT '',
    parent_conversation_id TEXT NOT NULL DEFAULT '',
    killed NUMERIC NOT NULL DEFAULT 0
)
"""


def make_db(path: Path, rows: list[tuple]) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA)
    conn.executemany(
        "INSERT INTO conversation_summaries (conversation_id, title, preview, step_count, "
        "last_modified_time, workspace_uris, status, project_id, parent_conversation_id, killed) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()
    return path


def row(cid, title="", preview="", *, mtime="2026-11-30 01:00:00+00:00", ws='["file:///home/u/a"]',
        status="CASCADE_RUN_STATUS_IDLE", parent="", killed=0, steps=3):
    return (cid, title, preview, steps, mtime, ws, status, "default", parent, killed)


class ConversationLoadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_missing_db_returns_empty_list(self) -> None:
        self.assertEqual(load_conversations(self.dir / "nope.db"), [])

    def test_corrupt_db_returns_empty_list(self) -> None:
        bad = self.dir / "bad.db"
        bad.write_bytes(b"this is not a sqlite database" * 100)
        self.assertEqual(load_conversations(bad), [])

    def test_killed_and_child_conversations_are_filtered(self) -> None:
        db = make_db(self.dir / "c.db", [
            row("alive", "Alive"),
            row("dead", "Dead", killed=1),
            row("child", "Child", parent="alive"),
        ])
        self.assertEqual([c.conversation_id for c in load_conversations(db)], ["alive"])
        self.assertEqual(
            {c.conversation_id for c in load_conversations(db, include_children=True)},
            {"alive", "child"},
        )

    def test_newest_first_and_limit(self) -> None:
        db = make_db(self.dir / "c.db", [
            row("old", "Old", mtime="2026-01-01 00:00:00+00:00"),
            row("new", "New", mtime="2026-11-01 00:00:00+00:00"),
            row("mid", "Mid", mtime="2026-06-01 00:00:00+00:00"),
        ])
        self.assertEqual([c.conversation_id for c in load_conversations(db)], ["new", "mid", "old"])
        self.assertEqual(len(load_conversations(db, limit=2)), 2)

    def test_title_falls_back_to_preview_then_short_id(self) -> None:
        db = make_db(self.dir / "c.db", [
            row("aaaaaaaa-1111", "", "First line here\nsecond line"),
            row("bbbbbbbb-2222", "", ""),
            row("cccccccc-3333", "Real title", "ignored preview"),
        ])
        titles = {c.conversation_id: c.title for c in load_conversations(db)}
        self.assertEqual(titles["aaaaaaaa-1111"], "First line here")
        self.assertEqual(titles["bbbbbbbb-2222"], "bbbbbbbb")
        self.assertEqual(titles["cccccccc-3333"], "Real title")

    def test_workspace_uri_is_decoded_with_spaces(self) -> None:
        db = make_db(self.dir / "c.db", [
            row("ws", "t", ws='["file:///data/data/com.termux/files/home/Project/My%20Repo%20%ED%95%9C"]'),
        ])
        conv = load_conversations(db)[0]
        self.assertEqual(conv.workspace_path, "/data/data/com.termux/files/home/Project/My Repo 한")

    def test_running_status_and_timestamp_with_nanoseconds(self) -> None:
        db = make_db(self.dir / "c.db", [
            row("r", "t", mtime="2026-11-30 01:52:07.538679243+00:00", status="CASCADE_RUN_STATUS_RUNNING"),
        ])
        conv = load_conversations(db)[0]
        self.assertTrue(conv.is_running)
        self.assertEqual(conv.last_modified_time, datetime(2026, 11, 30, 1, 52, 7, 538679, tzinfo=timezone.utc))


class WorkspaceTests(unittest.TestCase):
    def test_decode_workspace_handles_bad_input(self) -> None:
        self.assertEqual(decode_workspace("not json"), "")
        self.assertEqual(decode_workspace("{}"), "")
        self.assertEqual(decode_workspace('[""]'), "")
        self.assertEqual(decode_workspace('"file:///tmp/x"'), "/tmp/x")
        self.assertEqual(decode_workspace('["file:///a/b", "file:///c"]'), "/a/b")

    def test_discover_puts_all_first_then_recency_then_project_dirs(self) -> None:
        def conv(cid: str, ws: str) -> data.ConversationSummary:
            return data.ConversationSummary(cid, "t", "", 0, None, ws, "", "", "")

        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / "alpha").mkdir()
            (project / "beta").mkdir()
            (project / ".hidden").mkdir()
            (project / "file.txt").write_text("x")
            convs = [conv("1", "/w/second"), conv("2", "/w/first"), conv("3", "/w/second"), conv("4", "")]
            result = discover_workspaces(convs, project_root=project)
            self.assertEqual(result[0], ALL_WORKSPACES)
            self.assertEqual(result[1:3], ["/w/second", "/w/first"])
            self.assertEqual(result[3:], [str(project / "alpha"), str(project / "beta")])
            self.assertEqual(len(result), len(set(result)))

    def test_spellings_of_one_folder_are_listed_once(self) -> None:
        def conv(cid: str, ws: str) -> data.ConversationSummary:
            return data.ConversationSummary(cid, "t", "", 0, None, ws, "", "", "")

        convs = [conv("1", "/w/app/"), conv("2", "/w//gone/"), conv("3", "/w/./x")]
        result = discover_workspaces(convs, project_root=Path("/definitely/not/here"), added=["/w//app", "/w/app/"],
                                     hidden=["/w/gone/"])
        self.assertEqual(result, [ALL_WORKSPACES, "/w/app", "/w/x"])

    def test_conversation_paths_from_the_providers_are_canonical(self) -> None:
        self.assertEqual(decode_workspace('["file:///a/app/"]'), "/a/app")
        self.assertEqual(decode_workspace('["file:///a//app/."]'), "/a/app")

    def test_discover_survives_missing_project_root(self) -> None:
        result = discover_workspaces([], project_root=Path("/definitely/not/here"))
        self.assertEqual(result, [ALL_WORKSPACES])

    def test_filter_by_workspace_and_query(self) -> None:
        convs = [
            data.ConversationSummary("1", "Fix Login", "", 0, None, "/w/a", "", "", ""),
            data.ConversationSummary("2", "Docs", "login notes", 0, None, "/w/b", "", "", ""),
            data.ConversationSummary("3", "한글 제목", "", 0, None, "/w/a", "", "", ""),
        ]
        self.assertEqual([c.conversation_id for c in filter_conversations(convs, "/w/a")], ["1", "3"])
        self.assertEqual([c.conversation_id for c in filter_conversations(convs, ALL_WORKSPACES, "LOGIN")], ["1", "2"])
        self.assertEqual([c.conversation_id for c in filter_conversations(convs, "/w/a", "한글")], ["3"])


class TranscriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.brain = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, conv_id: str, lines: list[str]) -> None:
        log = self.brain / conv_id / ".system_generated" / "logs"
        log.mkdir(parents=True)
        (log / "transcript.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_missing_transcript_falls_back_to_empty(self) -> None:
        messages, stats = load_transcript("nope", brain_dir=self.brain)
        self.assertEqual(messages, [])
        self.assertFalse(stats.has_data)
        self.assertEqual(stats.usage_pct, 0.0)

    def test_path_traversal_ids_are_rejected(self) -> None:
        messages, stats = load_transcript("../etc", brain_dir=self.brain)
        self.assertEqual(messages, [])
        self.assertFalse(stats.has_data)

    def test_malformed_lines_are_skipped(self) -> None:
        self.write("c1", [
            "{not json",
            "[1, 2, 3]",
            json.dumps({"type": "USER_INPUT", "step_index": 0, "content": "hello there"}),
            "",
            json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "content": "hi back"}),
        ])
        messages, _ = load_transcript("c1", brain_dir=self.brain)
        self.assertEqual([(m.role, m.text) for m in messages], [("user", "hello there"), ("assistant", "hi back")])

    def test_user_request_wrappers_are_stripped(self) -> None:
        raw = (
            "<USER_REQUEST>\n패키지 최신화해줘\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\nThe current local time is: x\n</ADDITIONAL_METADATA>\n"
            "<USER_SETTINGS_CHANGE>\nchanged model\n</USER_SETTINGS_CHANGE>"
        )
        self.assertEqual(clean_user_text(raw), "패키지 최신화해줘")
        self.assertEqual(clean_user_text("<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>\nplain"), "plain")
        self.assertEqual(clean_user_text("<USER_REQUEST>unclosed"), "unclosed")

    def test_tool_only_planner_step_gets_tool_role(self) -> None:
        self.write("c2", [
            json.dumps({"type": "PLANNER_RESPONSE", "step_index": 0,
                        "tool_calls": [{"name": "run_command", "args": {}}, {"name": "view_file"}]}),
        ])
        messages, _ = load_transcript("c2", brain_dir=self.brain)
        self.assertEqual(messages[0].role, "tool")
        self.assertEqual(messages[0].tool_names, ("run_command", "view_file"))

    def test_generic_and_checkpoint_entries_are_not_messages(self) -> None:
        self.write("c3", [
            json.dumps({"type": "GENERIC", "step_index": 0, "content": "long command output"}),
            json.dumps({"type": "CHECKPOINT", "step_index": 1, "content": "summary"}),
        ])
        messages, _ = load_transcript("c3", brain_dir=self.brain)
        self.assertEqual(messages, [])

    def test_only_last_max_messages_are_kept(self) -> None:
        self.write("c4", [
            json.dumps({"type": "USER_INPUT", "step_index": i, "content": f"msg {i}"}) for i in range(10)
        ])
        messages, stats = load_transcript("c4", brain_dir=self.brain, max_messages=3)
        self.assertEqual([m.text for m in messages], ["msg 7", "msg 8", "msg 9"])
        self.assertEqual(stats.turn_count, 10)

    def test_gemini_token_math_uses_latest_entry_and_1m_window(self) -> None:
        self.write("g", [
            json.dumps({"type": "PLANNER_RESPONSE", "step_index": 0, "content": "a",
                        "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 10,
                        "created_at": "2026-10-06T02:52:54Z"}),
            json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "content": "b", "model": "gemini-3-flash",
                        "input_tokens": 11789, "cache_read_tokens": 1211, "output_tokens": 565,
                        "created_at": "2026-10-06T02:53:01Z"}),
        ])
        _, stats = load_transcript("g", brain_dir=self.brain)
        self.assertTrue(stats.has_data)
        self.assertEqual(stats.model, "gemini-3-flash")
        self.assertEqual(stats.input_tokens, 11789)
        self.assertEqual(stats.cache_read_tokens, 1211)
        self.assertEqual(stats.output_tokens, 565)
        self.assertEqual(stats.context_tokens, 13000)
        self.assertEqual(stats.estimated_window, 1_000_000)
        self.assertAlmostEqual(stats.usage_pct, 1.3)
        self.assertEqual(stats.last_turn_at, datetime(2026, 10, 6, 2, 53, 1, tzinfo=timezone.utc))

    def test_claude_model_uses_200k_window(self) -> None:
        self.write("cl", [
            json.dumps({"type": "PLANNER_RESPONSE", "step_index": 0, "content": "a", "model": "claude-sonnet-5-5",
                        "input_tokens": 100_000, "cache_read_tokens": 50_000, "output_tokens": 1}),
        ])
        _, stats = load_transcript("cl", brain_dir=self.brain)
        self.assertEqual(stats.estimated_window, 200_000)
        self.assertAlmostEqual(stats.usage_pct, 75.0)

    def test_gpt_oss_model_uses_128k_window_and_usage_is_capped(self) -> None:
        self.write("gp", [
            json.dumps({"type": "PLANNER_RESPONSE", "step_index": 0, "content": "a", "model": "gpt-oss-120b",
                        "input_tokens": 300_000, "cache_read_tokens": 0, "output_tokens": 1}),
        ])
        _, stats = load_transcript("gp", brain_dir=self.brain)
        self.assertEqual(stats.estimated_window, 128_000)
        self.assertEqual(stats.usage_pct, 100.0)

    def test_string_token_values_are_tolerated(self) -> None:
        self.write("st", [
            json.dumps({"type": "PLANNER_RESPONSE", "step_index": 0, "content": "a",
                        "input_tokens": "42", "cache_read_tokens": None, "output_tokens": True}),
        ])
        _, stats = load_transcript("st", brain_dir=self.brain)
        self.assertEqual(stats.input_tokens, 42)
        self.assertEqual(stats.cache_read_tokens, 0)
        self.assertEqual(stats.output_tokens, 0)

    def test_parse_time_variants(self) -> None:
        self.assertEqual(parse_time("2026-08-26T00:50:52Z"), datetime(2026, 8, 26, 0, 50, 52, tzinfo=timezone.utc))
        self.assertEqual(parse_time("2026-11-30 01:52:07.5+00:00").microsecond, 500000)
        self.assertIsNone(parse_time("yesterday"))
        self.assertIsNone(parse_time(None))


class QuotaTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_missing_quota_file_returns_none(self) -> None:
        self.assertIsNone(load_quota(self.dir / "agy.json"))

    def test_corrupt_quota_file_returns_none(self) -> None:
        path = self.dir / "agy.json"
        path.write_text("{broken", encoding="utf-8")
        self.assertIsNone(load_quota(path))

    def test_quota_fractions_are_converted_to_percent(self) -> None:
        path = self.dir / "agy.json"
        path.write_text(json.dumps({
            "model": "Gemini 4 Hydrogen (High)",
            "updated_at": 1796003444,
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.90778214},
                "gemini-weekly": {"remaining_fraction": 0.42},
            },
        }), encoding="utf-8")
        quota = load_quota(path)
        self.assertIsNotNone(quota)
        self.assertEqual(quota.model, "Gemini 4 Hydrogen (High)")
        self.assertAlmostEqual(quota.five_hour_remaining_pct, 90.778214)
        self.assertAlmostEqual(quota.weekly_remaining_pct, 42.0)
        self.assertIsNotNone(quota.updated_at)

    def test_quota_without_gemini_windows_returns_none(self) -> None:
        path = self.dir / "agy.json"
        path.write_text(json.dumps({"quota": {"3p-5h": {"remaining_fraction": 1}}}), encoding="utf-8")
        self.assertIsNone(load_quota(path))


class NullParentTests(unittest.TestCase):
    """A NULL parent is a top-level conversation, so it must not be filtered out with the children."""

    def test_null_parent_is_kept_and_child_is_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "summaries.db"
            nullable = SCHEMA.replace("parent_conversation_id TEXT NOT NULL DEFAULT ''", "parent_conversation_id TEXT")
            conn = sqlite3.connect(db)
            conn.execute(nullable)
            conn.execute(
                "INSERT INTO conversation_summaries (conversation_id, last_modified_time, workspace_uris, "
                "parent_conversation_id) VALUES ('top', '2026-11-30 01:00:00+00:00', '[]', NULL)"
            )
            conn.execute(
                "INSERT INTO conversation_summaries (conversation_id, last_modified_time, workspace_uris, "
                "parent_conversation_id) VALUES ('child', '2026-11-30 01:00:00+00:00', '[]', 'top')"
            )
            conn.commit()
            conn.close()
            self.assertEqual([c.conversation_id for c in load_conversations(db)], ["top"])


class StatsOnlyTranscriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.brain = Path(self._tmp.name)
        log = self.brain / "c1" / ".system_generated" / "logs"
        log.mkdir(parents=True)
        (log / "transcript.jsonl").write_text("\n".join([
            json.dumps({"type": "USER_INPUT", "step_index": 0, "content": "<USER_REQUEST>hello</USER_REQUEST>",
                        "created_at": "2026-11-30T01:00:00Z"}),
            json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "content": "hi", "model": "claude-sonnet-5-5",
                        "tool_calls": [{"name": "view_file"}], "input_tokens": 1000, "cache_read_tokens": 500,
                        "output_tokens": 20, "created_at": "2026-11-30T01:00:05Z"}),
        ]) + "\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_stats_match_the_full_load_but_no_messages_are_built(self) -> None:
        full_messages, full_stats = load_transcript("c1", brain_dir=self.brain)
        messages, stats = load_transcript("c1", brain_dir=self.brain, stats_only=True)
        self.assertEqual(messages, [])
        self.assertEqual(stats, full_stats)
        self.assertEqual((stats.turn_count, stats.context_tokens, stats.model), (1, 1500, "claude-sonnet-5-5"))
        self.assertEqual(len(full_messages), 2)

    def test_stats_only_skips_the_text_and_tool_helpers(self) -> None:
        with mock.patch.object(agy_provider, "clean_user_text", side_effect=AssertionError("built a message")), \
                mock.patch.object(agy_provider, "_tool_names", side_effect=AssertionError("built a message")):
            _messages, stats = load_transcript("c1", brain_dir=self.brain, stats_only=True)
        self.assertTrue(stats.has_data)


class CacheHomeTests(unittest.TestCase):
    def test_empty_xdg_cache_home_falls_back_to_home_cache(self) -> None:
        root = Path(__file__).resolve().parent.parent
        code = (
            "from cli_agent_desk import active_state, data, layout_store;"
            "print(data.AI_USAGE_CACHE);"
            "print(active_state.DEFAULT_STATE_PATH);"
            "print(layout_store.DEFAULT_LAYOUT_PATH)"
        )
        env = dict(os.environ, XDG_CACHE_HOME="")
        out = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True,
                             check=True).stdout.split()
        cache = Path.home() / ".cache"
        self.assertEqual(out, [
            str(cache / "ai-usage" / "agy.json"),
            str(cache / "cli-agent-desk" / "agy" / "active.json"),
            str(cache / "cli-agent-desk" / "agy" / "layout.json"),
        ])


class TermuxEnvTests(unittest.TestCase):
    def test_is_termux_detects_env_or_prefix(self) -> None:
        missing = Path("/definitely/not/termux")
        self.assertFalse(is_termux({}, prefix=missing))
        self.assertTrue(is_termux({"TERMUX_VERSION": "0.118.1"}, prefix=missing))
        self.assertTrue(is_termux({"PREFIX": str(missing)}, prefix=missing))
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(is_termux({}, prefix=Path(tmp)))

    def test_agy_env_adds_termux_version_only_on_termux(self) -> None:
        self.assertNotIn("TERMUX_VERSION", agy_env({"HOME": "/h"}, termux=False))
        self.assertEqual(agy_env({"HOME": "/h"}, termux=True)["TERMUX_VERSION"], "1")
        self.assertEqual(
            agy_env({"HOME": "/h", "TERMUX_VERSION": "0.118.1"}, termux=True)["TERMUX_VERSION"],
            "0.118.1",
        )



def _day(day: int) -> datetime:
    return datetime(2026, 1, day, tzinfo=timezone.utc)


class WorkspaceOrderTests(unittest.TestCase):
    """``discover_workspaces(order=...)``: ALL stays first, hidden folders stay out, and only the given lists are read."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        (self.project / "zeta").mkdir()
        (self.project / "Alpha").mkdir()
        self.alpha, self.zeta = str(self.project / "Alpha"), str(self.project / "zeta")
        # Newest activity first, as the conversation list gives them: /w/a (day 9), /w/b (7), /w/c (4); /w/a also on day 2.
        self.convs = [
            data.ConversationSummary("1", "t", "", 0, _day(9), "/w/a", "", "", ""),
            data.ConversationSummary("2", "t", "", 0, _day(7), "/w/b", "", "", ""),
            data.ConversationSummary("3", "t", "", 0, _day(4), "/w/c", "", "", ""),
            data.ConversationSummary("4", "t", "", 0, _day(2), "/w/a", "", "", ""),
        ]

    def test_recent_keeps_the_default_order(self) -> None:
        expected = [ALL_WORKSPACES, "/w/a", "/w/b", "/w/c", self.alpha, self.zeta]
        self.assertEqual(discover_workspaces(self.convs, project_root=self.project), expected)
        self.assertEqual(discover_workspaces(self.convs, project_root=self.project, order="recent"), expected)
        self.assertEqual(discover_workspaces(self.convs, project_root=self.project, order="bogus"), expected)

    def test_name_sorts_the_shown_names_case_insensitively(self) -> None:
        convs = [data.ConversationSummary("1", "t", "", 0, _day(1), path, "", "", "") for path in ("/w/beta", "/w/Gamma")]
        result = discover_workspaces(convs, project_root=self.project, order="name")
        self.assertEqual(result, [ALL_WORKSPACES, self.alpha, "/w/beta", "/w/Gamma", self.zeta])

    def test_name_sorts_a_disambiguated_name_by_what_is_shown(self) -> None:
        convs = [data.ConversationSummary("1", "t", "", 0, _day(1), path, "", "", "") for path in ("/b/App", "/a/app")]
        result = discover_workspaces(convs, project_root=Path(self.tmp.name) / "none", order="name")
        self.assertEqual(result, [ALL_WORKSPACES, "/a/app", "/b/App"])  # shown as "app (a)" and "App (b)"

    def test_created_is_the_earliest_conversation_newest_first_and_undated_folders_last(self) -> None:
        added = ["/x/first", "/x/second"]
        result = discover_workspaces(self.convs, project_root=self.project, added=added, order="created")
        # By earliest known conversation, newest first: /w/b (day 7), /w/c (4), /w/a (2); then the added folders, newest added first
        self.assertEqual(result, [ALL_WORKSPACES, "/w/b", "/w/c", "/w/a", "/x/second", "/x/first", self.alpha, self.zeta])

    def test_hidden_folders_stay_out_of_every_order(self) -> None:
        for order in ("recent", "name", "created"):
            with self.subTest(order=order):
                result = discover_workspaces(self.convs, project_root=self.project, hidden=["/w/b", self.zeta], order=order)
                self.assertNotIn("/w/b", result)
                self.assertNotIn(self.zeta, result)
                self.assertEqual(result[0], ALL_WORKSPACES)


if __name__ == "__main__":
    unittest.main()
