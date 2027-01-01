"""AgyProvider satisfies the Provider protocol, and its names and labels match today's agy literals."""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk.providers.agy import (  # noqa: E402
    AGY_LABELS,
    AGY_TMUX,
    AgyProvider,
    has_active_step,
    live_lock_ids,
    live_stamp,
    load_conversations,
    presence_pids,
)
from cli_agent_desk.providers.base import RUN_BUSY, RUN_IDLE, LiveSession, Provider  # noqa: E402

try:
    import fcntl
except ImportError:  # the lock tests need flock
    fcntl = None

requires_flock = unittest.skipIf(fcntl is None, "needs fcntl.flock")
STAMP = datetime(2026, 12, 1, tzinfo=timezone.utc)


@contextmanager
def held_lock(path: Path) -> Iterator[None]:
    """Hold ``path``'s flock from its own open file description, as an open agy session does."""
    path.touch()
    with path.open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def give_fd(proc: Path, pid: int, name: str, target: Path | str) -> None:
    """Fake ``<proc>/<pid>/fd/<name>`` as the symlink /proc shows for an open file."""
    fd_dir = proc / str(pid) / "fd"
    fd_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(str(target), fd_dir / name)


def make_db(path: Path, rows: list[tuple[str, str]]) -> None:
    """Write a conversation_summaries table of ``(conversation_id, status)`` rows, all last changed at ``STAMP``."""
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT,"
            " step_count INTEGER, last_modified_time TEXT, workspace_uris TEXT, status TEXT, project_id TEXT,"
            " parent_conversation_id TEXT, killed INTEGER NOT NULL DEFAULT 0)"
        )
        conn.executemany(
            "INSERT INTO conversation_summaries (conversation_id, title, step_count, last_modified_time,"
            " workspace_uris, status, project_id, parent_conversation_id)"
            " VALUES (?, ?, 1, '2026-12-01T00:00:00Z', '[]', ?, '', '')",
            [(conversation_id, conversation_id, status) for conversation_id, status in rows],
        )
        conn.commit()
    finally:
        conn.close()


def make_full_db(
    path: Path,
    rows: list[tuple[str, str, int, str, int]],
) -> None:
    """Write ``conversation_summaries`` with ``not_fully_idle``: ``(cid, status, not_fully_idle, parent_id, killed)``."""
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT,"
            " step_count INTEGER, last_modified_time TEXT, workspace_uris TEXT, status TEXT, project_id TEXT,"
            " parent_conversation_id TEXT, not_fully_idle NUMERIC NOT NULL DEFAULT 0,"
            " killed INTEGER NOT NULL DEFAULT 0)"
        )
        conn.executemany(
            "INSERT INTO conversation_summaries (conversation_id, title, step_count, last_modified_time,"
            " workspace_uris, status, project_id, parent_conversation_id, not_fully_idle, killed)"
            " VALUES (?, ?, 1, '2026-12-01T00:00:00Z', '[]', ?, '', ?, ?, ?)",
            [(cid, cid, status, parent_id, nfi, killed) for cid, status, nfi, parent_id, killed in rows],
        )
        conn.commit()
    finally:
        conn.close()


def make_conv_db(conversations_dir: Path, conv_id: str, statuses: list[int]) -> Path:
    """Write ``conversations/<conv_id>.db`` with a ``steps`` table holding the given integer statuses."""
    conversations_dir.mkdir(parents=True, exist_ok=True)
    db_file = conversations_dir / f"{conv_id}.db"
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER NOT NULL DEFAULT 0, status INTEGER NOT NULL DEFAULT 0)")
        conn.executemany(
            "INSERT INTO steps (idx, step_type, status) VALUES (?, 132, ?)",
            [(idx, status) for idx, status in enumerate(statuses)],
        )
        conn.commit()
    finally:
        conn.close()
    return db_file


class AgyProviderTests(unittest.TestCase):
    def test_satisfies_the_provider_protocol(self) -> None:
        self.assertIsInstance(AgyProvider(), Provider)

    def test_tmux_names_match_the_agy_literals(self) -> None:
        self.assertEqual(
            (AGY_TMUX.socket, AGY_TMUX.session, AGY_TMUX.in_tmux_env, AGY_TMUX.new_title, AGY_TMUX.option_prefix),
            ("cli-agent-desk-agy", "agy-desk", "CLI_AGENT_DESK_AGY_IN_TMUX", "new agy session", "agy"),
        )

    def test_ui_labels_match_the_agy_literals(self) -> None:
        self.assertEqual(
            (AGY_LABELS.provider, AGY_LABELS.quota_title, AGY_LABELS.run_status, AGY_LABELS.cache_read,
             AGY_LABELS.new_session_title),
            ("agy", "Quota (agy.json)", "Run status", "Cache read", "New agy session"),
        )
        self.assertEqual(
            AGY_LABELS.new_session_hint,
            "Press Enter to start new agy session here, or o to open in new window.",
        )

    def test_bin_name_is_the_agy_launcher(self) -> None:
        self.assertEqual(AgyProvider().bin_name, "desk-agy")
        self.assertEqual(AGY_TMUX.bin_name, "desk-agy")

    def test_argv_delegates_to_the_agy_commands(self) -> None:
        provider = AgyProvider()
        self.assertEqual(provider.new_argv(None), ["agy"])
        self.assertEqual(provider.resume_argv("abc"), ["agy", "-r", "abc"])

    def test_agy_reports_status_times(self) -> None:
        self.assertIs(AgyProvider.reports_status_since, True)


@requires_flock
class LiveLockIdsTests(unittest.TestCase):
    def test_only_a_lock_another_holder_has_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            presence = Path(tmp)
            (presence / "free.lock").touch()
            with held_lock(presence / "busy.lock"):
                self.assertEqual(live_lock_ids(presence), frozenset({"busy"}))
                self.assertEqual(live_lock_ids(presence), frozenset({"busy"}))  # probing leaves the hold alone
            self.assertEqual(live_lock_ids(presence), frozenset())

    def test_a_missing_presence_folder_has_no_open_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(live_lock_ids(Path(tmp) / "missing"), frozenset())


@requires_flock
class LoadConversationsLiveTests(unittest.TestCase):
    def test_a_running_or_open_session_is_alive_and_a_closed_idle_one_is_not(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            make_db(base / "conversation_summaries.db", [("run", "RUNNING"), ("open", "IDLE"), ("closed", "IDLE")])
            (base / "presence").mkdir()
            with held_lock(base / "presence" / "open.lock"):
                alive = {c.conversation_id: c.is_alive for c in load_conversations(base / "conversation_summaries.db")}
        self.assertEqual(alive, {"run": True, "open": True, "closed": False})


class PresenceFixture(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.presence = self.base / "presence"
        self.presence.mkdir()
        self.proc = self.base / "proc"
        self.proc.mkdir()


class PresencePidsTests(PresenceFixture):
    def test_the_pid_whose_fd_points_at_a_lock_is_mapped_to_its_conversation(self) -> None:
        give_fd(self.proc, 4242, "3", self.presence / "conv.lock")
        give_fd(self.proc, 4242, "0", "/dev/null")  # not a presence lock: ignored
        give_fd(self.proc, 4300, "5", self.base / "other" / "x.lock")  # outside the presence folder: ignored
        self.assertEqual(presence_pids(self.presence, self.proc), {"conv": 4242})

    def test_when_a_child_shares_the_lock_the_lower_pid_is_kept(self) -> None:
        give_fd(self.proc, 4300, "3", self.presence / "conv.lock")
        give_fd(self.proc, 4242, "3", self.presence / "conv.lock")
        self.assertEqual(presence_pids(self.presence, self.proc), {"conv": 4242})

    def test_a_missing_proc_maps_nothing(self) -> None:
        self.assertEqual(presence_pids(self.presence, self.base / "no-proc"), {})


@requires_flock
class LiveStatesTests(PresenceFixture):
    def setUp(self) -> None:
        super().setUp()
        make_db(self.base / "conversation_summaries.db", [("run", "RUNNING"), ("open", "IDLE"), ("closed", "IDLE")])
        self.provider = AgyProvider()
        self.provider.db_path = self.base / "conversation_summaries.db"
        self.provider.presence_dir = self.presence
        self.provider.proc_root = self.proc

    def test_running_open_and_unlisted_sessions_are_reported_and_closed_ones_are_not(self) -> None:
        give_fd(self.proc, 4242, "3", self.presence / "open.lock")
        give_fd(self.proc, 4343, "3", self.presence / "ghost.lock")
        with held_lock(self.presence / "open.lock"), held_lock(self.presence / "ghost.lock"):
            states = self.provider.live_states()
        self.assertEqual(states, {
            "run": LiveSession(RUN_BUSY, status_since=STAMP.timestamp()),
            "open": LiveSession(RUN_IDLE, status_since=STAMP.timestamp(), pid=4242),
            "ghost": LiveSession(RUN_IDLE, pid=4343),
        })


class LiveStampTests(PresenceFixture):
    def test_the_stamp_moves_with_the_db_and_its_wal_and_holds_still_otherwise(self) -> None:
        db = self.base / "conversation_summaries.db"
        wal = self.base / "conversation_summaries.db-wal"
        db.write_bytes(b"a")
        before = live_stamp(db, self.presence)
        self.assertEqual(live_stamp(db, self.presence), before)
        db.write_bytes(b"ab")
        after_db = live_stamp(db, self.presence)
        self.assertNotEqual(after_db, before)
        wal.write_bytes(b"w")
        self.assertNotEqual(live_stamp(db, self.presence), after_db)

    def test_a_missing_db_and_wal_stamp_as_none(self) -> None:
        self.assertEqual(live_stamp(self.base / "none.db", self.presence)[:2], (None, None))

    @requires_flock
    def test_the_stamp_moves_when_a_session_opens_and_closes(self) -> None:
        db = self.base / "conversation_summaries.db"
        db.write_bytes(b"a")
        closed = live_stamp(db, self.presence)
        with held_lock(self.presence / "open.lock"):
            opened = live_stamp(db, self.presence)
        self.assertNotEqual(opened, closed)
        self.assertEqual(live_stamp(db, self.presence), closed)

    def test_the_provider_stamp_uses_its_own_db_and_presence_folder(self) -> None:
        db = self.base / "conversation_summaries.db"
        db.write_bytes(b"a")
        provider = AgyProvider()
        provider.db_path = db
        provider.presence_dir = self.presence
        self.assertEqual(provider.live_stamp(), live_stamp(db, self.presence))

    @requires_flock
    def test_the_stamp_moves_when_an_open_sessions_conversation_db_or_wal_changes(self) -> None:
        db = self.base / "conversation_summaries.db"
        db.write_bytes(b"a")
        conv_dir = self.base / "conversations"
        conv_dir.mkdir()
        open_db = conv_dir / "open.db"
        open_wal = conv_dir / "open.db-wal"
        closed_db = conv_dir / "closed.db"
        open_db.write_bytes(b"1")
        closed_db.write_bytes(b"1")
        with held_lock(self.presence / "open.lock"):
            before = live_stamp(db, self.presence)
            closed_db.write_bytes(b"12")  # closed session changes do not move the stamp
            self.assertEqual(live_stamp(db, self.presence), before)
            open_db.write_bytes(b"12")
            after_db = live_stamp(db, self.presence)
            self.assertNotEqual(after_db, before)
            open_wal.write_bytes(b"w")
            self.assertNotEqual(live_stamp(db, self.presence), after_db)


class BackgroundTaskDetectionTests(PresenceFixture):
    def test_has_active_step_recognises_pending_running_and_generating_and_ignores_terminal_steps(self) -> None:
        conv_dir = self.base / "conversations"
        make_conv_db(conv_dir, "pending", [3, 1])
        make_conv_db(conv_dir, "bg", [3, 2, 3])  # step 1 still RUNNING after planner step 2 finished
        make_conv_db(conv_dir, "gen", [3, 8])
        make_conv_db(conv_dir, "done", [3, 4, 6, 7])
        (conv_dir / "corrupt.db").write_bytes(b"not sqlite")
        self.assertTrue(has_active_step("pending", conv_dir))
        self.assertTrue(has_active_step("bg", conv_dir))
        self.assertTrue(has_active_step("gen", conv_dir))
        self.assertFalse(has_active_step("done", conv_dir))
        self.assertTrue(has_active_step("corrupt", conv_dir))  # unreadable: busy, so the session is never reclaimed as idle
        self.assertFalse(has_active_step("missing", conv_dir))
        self.assertFalse(has_active_step("../escape", conv_dir))

    def test_a_locked_conversation_db_counts_as_busy_until_it_can_be_read(self) -> None:
        conv_dir = self.base / "conversations"
        db_file = make_conv_db(conv_dir, "held", [3, 4])  # terminal steps only: idle while the DB can be read
        self.assertFalse(has_active_step("held", conv_dir))
        locker = sqlite3.connect(db_file)
        try:
            locker.execute("BEGIN EXCLUSIVE")
            self.assertTrue(has_active_step("held", conv_dir))
        finally:
            locker.rollback()
            locker.close()
        self.assertFalse(has_active_step("held", conv_dir))

    def test_not_fully_idle_marks_an_idle_summary_as_running_and_alive(self) -> None:
        db = self.base / "conversation_summaries.db"
        make_full_db(db, [
            ("bg", "CASCADE_RUN_STATUS_IDLE", 1, "", 0),
            ("idle", "CASCADE_RUN_STATUS_IDLE", 0, "", 0),
        ])
        convs = {c.conversation_id: c for c in load_conversations(db)}
        self.assertTrue(convs["bg"].is_running)
        self.assertTrue(convs["bg"].is_alive)
        self.assertFalse(convs["idle"].is_running)
        self.assertFalse(convs["idle"].is_alive)

    @requires_flock
    def test_open_session_with_active_step_is_running_even_when_summary_was_reset_to_idle(self) -> None:
        db = self.base / "conversation_summaries.db"
        make_full_db(db, [
            ("open_bg", "CASCADE_RUN_STATUS_IDLE", 0, "", 0),
            ("open_idle", "CASCADE_RUN_STATUS_IDLE", 0, "", 0),
            ("closed_stale", "CASCADE_RUN_STATUS_IDLE", 0, "", 0),
        ])
        conv_dir = self.base / "conversations"
        make_conv_db(conv_dir, "open_bg", [3, 2, 3])
        make_conv_db(conv_dir, "open_idle", [3, 6, 7])
        make_conv_db(conv_dir, "closed_stale", [3, 2])  # unlocked: must not count as running
        give_fd(self.proc, 4242, "3", self.presence / "open_bg.lock")
        give_fd(self.proc, 4343, "3", self.presence / "open_idle.lock")

        provider = AgyProvider()
        provider.db_path = db
        provider.presence_dir = self.presence
        provider.proc_root = self.proc
        with held_lock(self.presence / "open_bg.lock"), held_lock(self.presence / "open_idle.lock"):
            convs = {c.conversation_id: c for c in provider.list_conversations()}
            states = provider.live_states()

        self.assertTrue(convs["open_bg"].is_running)
        self.assertTrue(convs["open_bg"].is_alive)
        self.assertFalse(convs["open_idle"].is_running)
        self.assertTrue(convs["open_idle"].is_alive)
        self.assertFalse(convs["closed_stale"].is_running)
        self.assertFalse(convs["closed_stale"].is_alive)
        self.assertEqual(states, {
            "open_bg": LiveSession(RUN_BUSY, status_since=STAMP.timestamp(), pid=4242),
            "open_idle": LiveSession(RUN_IDLE, status_since=STAMP.timestamp(), pid=4343),
        })

    @requires_flock
    def test_open_parent_with_a_running_child_subagent_is_running(self) -> None:
        db = self.base / "conversation_summaries.db"
        make_full_db(db, [
            ("p_step", "CASCADE_RUN_STATUS_IDLE", 0, "", 0),
            ("c_step", "CASCADE_RUN_STATUS_IDLE", 0, "p_step", 0),
            ("p_nfi", "CASCADE_RUN_STATUS_IDLE", 0, "", 0),
            ("c_nfi", "CASCADE_RUN_STATUS_IDLE", 1, "p_nfi", 0),
            ("p_done", "CASCADE_RUN_STATUS_IDLE", 0, "", 0),
            ("c_done", "CASCADE_RUN_STATUS_IDLE", 0, "p_done", 0),
            ("c_killed", "CASCADE_RUN_STATUS_RUNNING", 1, "p_done", 1),
        ])
        conv_dir = self.base / "conversations"
        make_conv_db(conv_dir, "p_step", [3])
        make_conv_db(conv_dir, "c_step", [3, 8])  # child generating despite summary reset
        make_conv_db(conv_dir, "p_nfi", [3])
        make_conv_db(conv_dir, "p_done", [3])
        make_conv_db(conv_dir, "c_done", [3])

        with (
            held_lock(self.presence / "p_step.lock"),
            held_lock(self.presence / "p_nfi.lock"),
            held_lock(self.presence / "p_done.lock"),
        ):
            convs = {c.conversation_id: c for c in load_conversations(db)}

        self.assertEqual(
            {cid: convs[cid].is_running for cid in ("p_step", "p_nfi", "p_done")},
            {"p_step": True, "p_nfi": True, "p_done": False},
        )

    @requires_flock
    def test_open_session_is_busy_while_the_summary_db_is_locked(self) -> None:
        db = self.base / "locked_summaries.db"
        make_full_db(db, [("open", "CASCADE_RUN_STATUS_IDLE", 0, "", 0)])
        make_conv_db(self.base / "conversations", "open", [3, 6])  # its own steps are all terminal
        give_fd(self.proc, 4242, "3", self.presence / "open.lock")
        provider = AgyProvider()
        provider.db_path = db
        provider.presence_dir = self.presence
        provider.proc_root = self.proc
        locker = sqlite3.connect(db)
        try:
            locker.execute("BEGIN EXCLUSIVE")
            with held_lock(self.presence / "open.lock"):
                states = provider.live_states()
        finally:
            locker.rollback()
            locker.close()
        self.assertEqual(states, {"open": LiveSession(RUN_BUSY, pid=4242)})

    @requires_flock
    def test_unlisted_open_session_with_active_step_is_reported_busy(self) -> None:
        db = self.base / "conversation_summaries.db"
        make_full_db(db, [])
        make_conv_db(self.base / "conversations", "old_bg", [3, 2])
        give_fd(self.proc, 5151, "3", self.presence / "old_bg.lock")
        provider = AgyProvider()
        provider.db_path = db
        provider.presence_dir = self.presence
        provider.proc_root = self.proc
        with held_lock(self.presence / "old_bg.lock"):
            states = provider.live_states()
        self.assertEqual(states, {"old_bg": LiveSession(RUN_BUSY, pid=5151)})


if __name__ == "__main__":
    unittest.main()
