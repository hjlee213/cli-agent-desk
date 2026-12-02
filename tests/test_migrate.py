"""Tests for moving provider state out of the directories used before the rename (``~/.cache/claude-tui`` and so on)."""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import __main__ as cli  # noqa: E402
from cli_agent_desk import migrate  # noqa: E402
from cli_agent_desk.active_state import ActiveState, read_active_state, write_active_state  # noqa: E402
from cli_agent_desk.layout_store import SavedLayout, read_layout, write_layout  # noqa: E402
from cli_agent_desk.providers.claude import ClaudeProvider  # noqa: E402
from cli_agent_desk.workspace_store import WorkspacePrefs, read_workspace_prefs, write_workspace_prefs  # noqa: E402

ACTIVE = ActiveState(conversation_id="conv-1", workspace_path="/home/me/project", title="Fix the build",
                     launched_at="2026-12-01T10:00:00+00:00", known_ids=("conv-0", "conv-1"))
LAYOUT = SavedLayout(left_width=30, right_width=40, left_delta=2, right_delta=-1)
PREFS = WorkspacePrefs(added=("/home/me/project",), hidden=("/tmp",))


class MigrationTestCase(unittest.TestCase):
    """A temporary home with ``cache`` and ``config`` roots and a claude provider under the new names."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cache = root / "cache"
        self.config = root / "config"
        env = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.cache), "XDG_CONFIG_HOME": str(self.config)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._tmp.cleanup)
        self.provider = SimpleNamespace(
            name="claude",
            state_dir=self.cache / "cli-agent-desk" / "claude",
            config_dir=self.config / "cli-agent-desk" / "claude",
        )
        self.old_state = self.cache / "claude-tui"
        self.old_config = self.config / "claude-tui"

    def write_old_state(self) -> None:
        write_active_state(ACTIVE, self.old_state / "active.json")
        write_layout(LAYOUT, self.old_state / "layout.json")
        (self.old_state / "index.json").write_text('{"conversations": []}\n', encoding="utf-8")
        write_workspace_prefs(PREFS, self.old_config / "workspaces.json")


class LegacyPairTests(MigrationTestCase):
    def test_the_real_providers_name_their_old_directories(self) -> None:
        self.assertEqual(migrate.LEGACY_NAMES, {"claude": "claude-tui", "agy": "agy-tui"})
        self.assertEqual(migrate.legacy_pairs(self.provider), [
            (self.old_state, self.provider.state_dir),
            (self.old_config, self.provider.config_dir),
        ])

    def test_the_claude_provider_defaults_to_the_new_directories(self) -> None:
        provider = ClaudeProvider(claude_dir=Path(self._tmp.name) / "claude")
        self.assertEqual(provider.state_dir, self.cache / "cli-agent-desk" / "claude")
        self.assertEqual(provider.config_dir, self.config / "cli-agent-desk" / "claude")

    def test_a_provider_without_old_directories_has_nothing_to_move(self) -> None:
        self.assertEqual(migrate.migrate_legacy_state(SimpleNamespace(name="codex")), [])


class SurvivalTests(MigrationTestCase):
    def test_layout_workspaces_and_active_conversation_survive_at_the_new_paths(self) -> None:
        self.write_old_state()
        outcomes = migrate.migrate_legacy_state(self.provider)
        self.assertEqual([outcome for _, _, outcome in outcomes], [migrate.MOVED, migrate.MOVED])

        self.assertEqual(read_active_state(self.provider.state_dir / "active.json"), ACTIVE)
        self.assertEqual(read_layout(self.provider.state_dir / "layout.json"), LAYOUT)
        self.assertEqual(read_workspace_prefs(self.provider.config_dir / "workspaces.json"), PREFS)
        self.assertTrue((self.provider.state_dir / "index.json").is_file())

    def test_old_paths_become_links_to_the_new_ones(self) -> None:
        self.write_old_state()
        migrate.migrate_legacy_state(self.provider)
        for old, new in ((self.old_state, self.provider.state_dir), (self.old_config, self.provider.config_dir)):
            self.assertTrue(old.is_symlink(), old)
            self.assertEqual(old.resolve(), new.resolve())
            self.assertTrue(new.is_dir() and not new.is_symlink(), new)
        self.assertEqual(sorted(p.name for p in self.cache.iterdir()), ["claude-tui", "cli-agent-desk"])

    def test_old_code_writing_through_the_link_lands_in_the_new_directory(self) -> None:
        self.write_old_state()
        migrate.migrate_legacy_state(self.provider)
        moved = ActiveState(conversation_id="conv-2", workspace_path="/home/me/other")
        write_active_state(moved, self.old_state / "active.json")
        self.assertEqual(read_active_state(self.provider.state_dir / "active.json"), moved)


class IdempotenceTests(MigrationTestCase):
    def test_a_second_run_only_reports_the_links(self) -> None:
        self.write_old_state()
        migrate.migrate_legacy_state(self.provider)
        again = migrate.migrate_legacy_state(self.provider)
        self.assertEqual([outcome for _, _, outcome in again], [migrate.LINKED, migrate.LINKED])
        self.assertEqual(read_active_state(self.provider.state_dir / "active.json"), ACTIVE)

    def test_no_old_directory_creates_nothing(self) -> None:
        outcomes = migrate.migrate_legacy_state(self.provider)
        self.assertEqual([outcome for _, _, outcome in outcomes], [migrate.ABSENT, migrate.ABSENT])
        self.assertFalse(self.cache.exists())
        self.assertFalse(self.config.exists())

    def test_an_empty_new_directory_does_not_block_the_move(self) -> None:
        self.write_old_state()
        self.provider.state_dir.mkdir(parents=True)
        self.assertEqual(migrate.migrate_dir(self.old_state, self.provider.state_dir), migrate.MOVED)
        self.assertEqual(read_layout(self.provider.state_dir / "layout.json"), LAYOUT)


class InterruptedRunTests(MigrationTestCase):
    def test_a_leftover_staging_copy_is_replaced(self) -> None:
        self.write_old_state()
        staging = self.provider.state_dir.with_name("claude.migrating")
        staging.mkdir(parents=True)
        (staging / "layout.json").write_text("half", encoding="utf-8")
        self.assertEqual(migrate.migrate_dir(self.old_state, self.provider.state_dir), migrate.MOVED)
        self.assertFalse(staging.exists())
        self.assertEqual(read_layout(self.provider.state_dir / "layout.json"), LAYOUT)

    def test_a_run_stopped_after_the_copy_is_finished(self) -> None:
        self.write_old_state()
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("stop")):
            with self.assertRaises(OSError):
                migrate.migrate_dir(self.old_state, self.provider.state_dir)
        # The copy is complete and the old data is parked, not gone.
        parked = self.cache / "claude-tui.migrated"
        self.assertEqual(read_active_state(parked / "active.json"), ACTIVE)
        self.assertEqual(migrate.migrate_dir(self.old_state, self.provider.state_dir), migrate.MOVED)
        self.assertFalse(parked.exists())
        self.assertTrue(self.old_state.is_symlink())
        self.assertEqual(read_active_state(self.old_state / "active.json"), ACTIVE)

    def test_a_run_stopped_before_parking_continues_when_both_copies_match(self) -> None:
        self.write_old_state()
        real_rename = Path.rename

        def rename_but_not_park(path: Path, target: Path) -> Path:
            if Path(target).name.endswith(".migrated"):
                raise OSError("stop")
            return real_rename(path, target)

        with mock.patch.object(Path, "rename", autospec=True, side_effect=rename_but_not_park):
            with self.assertRaises(OSError):
                migrate.migrate_dir(self.old_state, self.provider.state_dir)
        self.assertTrue(self.old_state.is_dir() and not self.old_state.is_symlink())
        self.assertTrue(self.provider.state_dir.is_dir())
        self.assertEqual(migrate.migrate_dir(self.old_state, self.provider.state_dir), migrate.MOVED)
        self.assertTrue(self.old_state.is_symlink())

    def test_a_failed_copy_leaves_the_old_directory_untouched(self) -> None:
        self.write_old_state()
        with mock.patch.object(migrate, "_same_tree", return_value=False):
            with self.assertRaises(OSError):
                migrate.migrate_dir(self.old_state, self.provider.state_dir)
        self.assertTrue(self.old_state.is_dir() and not self.old_state.is_symlink())
        self.assertEqual(read_active_state(self.old_state / "active.json"), ACTIVE)
        self.assertFalse(self.provider.state_dir.exists())
        self.assertFalse(self.provider.state_dir.with_name("claude.migrating").exists())


class ConflictTests(MigrationTestCase):
    def test_different_data_at_both_paths_is_left_alone(self) -> None:
        self.write_old_state()
        write_layout(SavedLayout(left_width=99), self.provider.state_dir / "layout.json")
        self.assertEqual(migrate.migrate_dir(self.old_state, self.provider.state_dir), migrate.CONFLICT)
        self.assertEqual(read_layout(self.old_state / "layout.json"), LAYOUT)
        self.assertEqual(read_layout(self.provider.state_dir / "layout.json"), SavedLayout(left_width=99))
        self.assertFalse(self.old_state.is_symlink())

    def test_a_link_to_somewhere_else_is_left_alone(self) -> None:
        elsewhere = Path(self._tmp.name) / "elsewhere"
        elsewhere.mkdir()
        self.cache.mkdir()
        self.old_state.symlink_to(elsewhere, target_is_directory=True)
        self.assertEqual(migrate.migrate_dir(self.old_state, self.provider.state_dir), migrate.FOREIGN)
        self.assertEqual(self.old_state.resolve(), elsewhere.resolve())

    def test_a_file_at_the_old_path_is_left_alone(self) -> None:
        self.cache.mkdir()
        self.old_state.write_text("not a directory", encoding="utf-8")
        self.assertEqual(migrate.migrate_dir(self.old_state, self.provider.state_dir), migrate.FOREIGN)
        self.assertTrue(self.old_state.is_file())


class CliMigrationTests(unittest.TestCase):
    def test_launch_paths_migrate_and_read_only_commands_do_not(self) -> None:
        cases = [
            (["--provider", "claude", "--kill"], False),
            (["--provider", "claude", "--once"], False),
            (["--provider", "claude", "--pane", "right", "--once"], False),
            (["--provider", "claude", "--install-statusline"], False),
            (["--provider", "claude", "--standalone"], True),
        ]
        for argv, migrates in cases:
            with self.subTest(argv=argv), \
                    mock.patch.object(cli, "migrate_legacy_state", return_value=[]) as moved, \
                    mock.patch.object(cli, "kill_workspace", return_value=False), \
                    mock.patch.object(cli, "tmux_available", return_value=True), \
                    mock.patch.object(cli, "build_snapshot"), mock.patch.object(cli, "build_pane_snapshot"), \
                    mock.patch.object(cli, "render_screen", return_value=""), \
                    mock.patch.object(cli, "render_pane", return_value=""), \
                    mock.patch.object(cli, "_run", return_value=0), \
                    redirect_stderr(io.StringIO()), mock.patch("sys.stdout", io.StringIO()):
                cli.main(argv)
                self.assertEqual(moved.called, migrates)

    def test_conflicts_and_failures_are_reported_without_stopping_the_launch(self) -> None:
        provider = ClaudeProvider()
        old, new = Path("/old"), Path("/new")
        for result, expected in (
            ([(old, new, migrate.CONFLICT)], "both hold data"),
            ([(old, new, migrate.FOREIGN)], "not moved"),
            (OSError("disk full"), "could not move old state"),
        ):
            with self.subTest(expected=expected):
                kwargs = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
                err = io.StringIO()
                with mock.patch.object(cli, "migrate_legacy_state", **kwargs), redirect_stderr(err):
                    cli._migrate_state(provider)
                self.assertIn(expected, err.getvalue())
                self.assertTrue(err.getvalue().startswith("desk-claude: "))


if __name__ == "__main__":
    unittest.main()
