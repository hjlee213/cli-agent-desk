"""Tests for the shared active-conversation state file and new-conversation resolution."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import active_state as active  # noqa: E402
from cli_agent_desk.active_state import ActiveState, read_active_state, resolve_new_conversation, write_active_state  # noqa: E402
from helpers import RUNNING, conv  # noqa: E402

LAUNCHED = "2026-11-30T12:00:00+00:00"
T0 = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


class StateFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name) / "nested" / "desk-agy"
        self.path = self.dir / "active.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_round_trip_keeps_every_field(self) -> None:
        original = ActiveState("abc", "/w/one", "Title", LAUNCHED, ("x", "y"))
        write_active_state(original, self.path)
        self.assertEqual(read_active_state(self.path), original)
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(set(payload), {"conversation_id", "workspace_path", "title", "launched_at", "known_ids"})
        self.assertEqual(payload["known_ids"], ["x", "y"])

    def test_null_conversation_id_round_trips_as_none(self) -> None:
        write_active_state(ActiveState(None, "/w", "new", LAUNCHED, ()), self.path)
        self.assertIsNone(read_active_state(self.path).conversation_id)
        self.assertIn('"conversation_id": null', self.path.read_text(encoding="utf-8"))

    def test_missing_corrupt_or_wrong_shape_files_read_as_none(self) -> None:
        self.assertIsNone(read_active_state(self.path))
        self.dir.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(read_active_state(self.path))
        self.path.write_text("[1, 2]", encoding="utf-8")
        self.assertIsNone(read_active_state(self.path))

    def test_bad_field_types_fall_back_to_defaults(self) -> None:
        self.dir.mkdir(parents=True)
        self.path.write_text(json.dumps({"conversation_id": 7, "known_ids": "nope", "title": None}), encoding="utf-8")
        state = read_active_state(self.path)
        self.assertIsNone(state.conversation_id)
        self.assertEqual(state.known_ids, ())
        self.assertEqual(state.title, "")

    def test_write_is_atomic_and_leaves_no_temp_files(self) -> None:
        write_active_state(ActiveState("one", "/w", "t", LAUNCHED, ()), self.path)
        write_active_state(ActiveState("two", "/w", "t", LAUNCHED, ()), self.path)
        self.assertEqual(read_active_state(self.path).conversation_id, "two")
        leftovers = [p.name for p in self.dir.iterdir() if p.name != "active.json"]
        self.assertEqual(leftovers, [])

    def test_failed_replace_keeps_the_old_file_and_cleans_up(self) -> None:
        write_active_state(ActiveState("keep", "/w", "t", LAUNCHED, ()), self.path)
        with mock.patch.object(active.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                write_active_state(ActiveState("lost", "/w", "t", LAUNCHED, ()), self.path)
        self.assertEqual(read_active_state(self.path).conversation_id, "keep")
        leftovers = [p.name for p in self.dir.iterdir() if p.name != "active.json"]
        self.assertEqual(leftovers, [])
        self.assertTrue(os.path.exists(self.path))


class ResolveNewConversationTests(unittest.TestCase):
    def state(self, **overrides) -> ActiveState:
        base = dict(conversation_id=None, workspace_path="/w/one", title="new", launched_at=LAUNCHED, known_ids=("old",))
        base.update(overrides)
        return ActiveState(**base)

    def test_nothing_new_resolves_to_none(self) -> None:
        convs = [conv("old", "/w/one", last_modified_time=T0 + timedelta(seconds=60))]
        self.assertIsNone(resolve_new_conversation(convs, self.state()))

    def test_known_ids_and_children_are_excluded(self) -> None:
        convs = [
            conv("old", "/w/one", last_modified_time=T0 + timedelta(seconds=60)),
            conv("child", "/w/one", last_modified_time=T0 + timedelta(seconds=70), parent_conversation_id="old"),
        ]
        self.assertIsNone(resolve_new_conversation(convs, self.state()))

    def test_conversations_touched_before_launch_are_ignored(self) -> None:
        convs = [conv("stale", "/w/one", last_modified_time=T0 + timedelta(seconds=-30))]
        self.assertIsNone(resolve_new_conversation(convs, self.state()))

    def test_touched_at_or_after_launch_counts(self) -> None:
        convs = [conv("fresh", "/w/one", last_modified_time=T0 + timedelta(seconds=0))]
        found = resolve_new_conversation(convs, self.state())
        self.assertEqual(found.conversation_id, "fresh")

    def test_same_workspace_beats_newer_other_workspace(self) -> None:
        convs = [
            conv("elsewhere", "/w/two", last_modified_time=T0 + timedelta(seconds=500), status=RUNNING),
            conv("here", "/w/one", last_modified_time=T0 + timedelta(seconds=10)),
        ]
        self.assertEqual(resolve_new_conversation(convs, self.state()).conversation_id, "here")

    def test_running_beats_idle_then_newest_wins(self) -> None:
        convs = [
            conv("idle-new", "/w/one", last_modified_time=T0 + timedelta(seconds=50)),
            conv("running-old", "/w/one", last_modified_time=T0 + timedelta(seconds=20), status=RUNNING),
        ]
        self.assertEqual(resolve_new_conversation(convs, self.state()).conversation_id, "running-old")
        convs = [conv("a", "/w/one", last_modified_time=T0 + timedelta(seconds=20)), conv("b", "/w/one", last_modified_time=T0 + timedelta(seconds=40))]
        self.assertEqual(resolve_new_conversation(convs, self.state()).conversation_id, "b")

    def test_no_launch_time_still_excludes_known_ids(self) -> None:
        convs = [conv("old", "/w/one", last_modified_time=T0 + timedelta(seconds=0)), conv("new", "/w/one", last_modified_time=T0 + timedelta(seconds=0))]
        found = resolve_new_conversation(convs, self.state(launched_at=""))
        self.assertEqual(found.conversation_id, "new")

    def test_empty_workspace_path_does_not_count_as_a_match(self) -> None:
        convs = [conv("x", "", last_modified_time=T0 + timedelta(seconds=5))]
        self.assertEqual(resolve_new_conversation(convs, self.state(workspace_path="")).conversation_id, "x")


if __name__ == "__main__":
    unittest.main()
