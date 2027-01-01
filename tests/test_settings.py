"""desk-cli's settings: the config file, the settings screen, precedence on the command line, the live update of a running
desk, and the button that opens the screen. Tmux is faked; the real popup is checked in ``test_settings_popup``.
"""

from __future__ import annotations

import functools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import __main__ as cli  # noqa: E402
from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import desk as desk_mod  # noqa: E402
from cli_agent_desk import settings as settings_mod  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk import ui  # noqa: E402
from cli_agent_desk.keys import MouseEvent  # noqa: E402
from cli_agent_desk import statusline as statusline_mod  # noqa: E402
from cli_agent_desk.providers import get_provider  # noqa: E402
from helpers import skip_state_migration  # noqa: E402

setUpModule = skip_state_migration
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def which_all(name: str) -> str | None:
    return f"/usr/bin/{name}"


class ConfigTempMixin:
    """Points XDG config and cache at a temporary directory and names desk-cli's config directory."""

    def make_config_root(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.root, "XDG_CACHE_HOME": self.root})
        env.start()
        self.addCleanup(env.stop)
        cli_env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(Path(self.root) / "claude")})  # the quota rows' files
        cli_env.start()
        self.addCleanup(cli_env.stop)
        agy_dir = mock.patch.object(statusline_mod, "AGY_DATA_DIR", Path(self.root) / "agy")
        agy_dir.start()
        self.addCleanup(agy_dir.stop)
        os.environ.pop(desk_mod.DESK_CLI_TMUX.in_tmux_env, None)  # a desk-cli pane must not look like one of the workspace's
        self.config_dir = Path(self.root) / "cli-agent-desk" / "desk-cli"

    def save(self, changes: dict) -> None:
        desk_mod.write_config(self.config_dir, changes)


class ReadSettingsTests(ConfigTempMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.make_config_root()

    def test_valid_values_are_read(self) -> None:
        self.save({"layout": "columns", "interval": 120, "mascot": False, "accent": "red", "idle_ttl": 2.5, "idle_cap": 0,
                   "default_provider": "agy"})
        self.assertEqual(desk_mod.read_settings(self.config_dir), desk_mod.DeskSettings(
            layout="columns", interval=120, mascot=False, accent="red", idle_ttl=2.5, idle_cap=0, default_provider="agy"))

    def test_wrong_types_and_ranges_read_as_missing(self) -> None:
        self.save({"layout": "left", "interval": "60", "mascot": "yes", "accent": "purple", "idle_ttl": -1,
                   "idle_cap": 1.5, "default_provider": 7})
        self.assertEqual(desk_mod.read_settings(self.config_dir), desk_mod.DeskSettings())
        self.save({"interval": True, "idle_cap": True, "idle_ttl": float("inf")})
        self.assertEqual(desk_mod.read_settings(self.config_dir), desk_mod.DeskSettings())

    def test_a_broken_or_non_object_file_reads_as_defaults(self) -> None:
        self.config_dir.mkdir(parents=True)
        for text in ("{broken", "[1, 2]", ""):
            (self.config_dir / desk_mod.CONFIG_FILE).write_text(text, encoding="utf-8")
            self.assertEqual(desk_mod.read_settings(self.config_dir), desk_mod.DeskSettings(), text)
        self.assertEqual((self.config_dir / desk_mod.CONFIG_FILE).read_text(encoding="utf-8"), "")  # reading never writes

    def test_saving_one_setting_keeps_the_others_and_unknown_keys(self) -> None:
        self.save({"other": {"nested": 1}, "interval": 30})
        self.save({"accent": "gray"})
        self.assertEqual(json.loads((self.config_dir / desk_mod.CONFIG_FILE).read_text(encoding="utf-8")),
                         {"other": {"nested": 1}, "interval": 30, "accent": "gray"})

    def test_a_read_error_is_raised_and_the_file_is_not_moved_aside(self) -> None:
        self.config_dir.mkdir(parents=True)
        path = self.config_dir / desk_mod.CONFIG_FILE
        path.write_text('{"mascot": false}', encoding="utf-8")
        with mock.patch.object(Path, "read_text", side_effect=OSError(5, "Input/output error")):
            with self.assertRaises(OSError):
                desk_mod.write_config(self.config_dir, {"mascot": True})
        self.assertEqual(path.read_text(encoding="utf-8"), '{"mascot": false}')  # the user's settings are kept
        self.assertEqual([entry.name for entry in self.config_dir.iterdir()], [desk_mod.CONFIG_FILE])

    def test_saving_over_a_broken_file_moves_the_old_copy_aside(self) -> None:
        self.config_dir.mkdir(parents=True)
        (self.config_dir / desk_mod.CONFIG_FILE).write_text("{broken", encoding="utf-8")
        aside = desk_mod.write_config(self.config_dir, {"mascot": True})
        self.assertIsNotNone(aside)
        self.assertEqual(aside.read_text(encoding="utf-8"), "{broken")
        self.assertEqual(desk_mod.read_config(self.config_dir), {"mascot": True})


class AccentTests(unittest.TestCase):
    def test_desk_cli_takes_the_named_accent_on_every_label_set(self) -> None:
        labels = get_provider("claude").labels
        red = desk_mod.desk_labels(labels, "red")
        self.assertEqual((red.accent_sgr, red.accent_tmux), ("38;5;160", "colour160"))
        self.assertEqual(desk_mod.desk_labels(labels, desk_mod.DEFAULT_ACCENT).accent_tmux, "colour35")  # green by default
        self.assertEqual(desk_mod.desk_labels(labels, "nope").accent_sgr, "38;5;35")
        self.assertEqual(red.glyph_sgr, labels.glyph_sgr)  # the provider's own colours stay

    def test_brand_is_the_providers_own_accent_and_a_named_colour_replaces_it(self) -> None:
        labels = get_provider("claude").labels
        brand = desk_mod.desk_labels(labels, desk_mod.BRAND_ACCENT)
        self.assertEqual((brand.accent_sgr, brand.accent_tmux), (labels.accent_sgr, labels.accent_tmux))
        self.assertEqual(desk_mod.desk_labels(labels, "red").accent_sgr, "38;5;160")

    def test_every_accent_is_a_256_colour_pair(self) -> None:
        for name, (sgr, tmux) in desk_mod.ACCENTS.items():
            self.assertTrue(sgr.startswith("38;5;"), name)
            self.assertTrue(tmux.startswith("colour"), name)


class SettingsScreenTests(ConfigTempMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.make_config_root()
        self.screen = settings_mod.SettingsScreen(self.config_dir, ("agy", "claude"))

    def item(self, key: str) -> None:
        self.screen.cursor = [name for name, _label in settings_mod.ITEMS].index(key)

    def saved(self) -> dict:
        return desk_mod.read_config(self.config_dir)

    def test_change_steps_through_the_presets_and_saves_each_step(self) -> None:
        self.item("interval")
        self.screen.change(1)  # 60 is the default, so the next preset is 120
        self.assertEqual(self.saved()["interval"], 120)
        self.assertEqual(self.screen.values()["interval"], 120)
        self.screen.change(-1)
        self.assertEqual(self.saved()["interval"], 60)

    def test_a_value_set_by_hand_is_kept_as_one_of_the_choices(self) -> None:
        self.save({"interval": 45})
        self.item("interval")
        self.screen.change(1)  # 45 is not a preset: it is listed last, so the next step wraps to 15
        self.assertEqual(self.saved()["interval"], 15)

    def test_provider_choices_are_the_installed_clis(self) -> None:
        self.item("default_provider")
        self.screen.change(1)
        self.assertEqual(self.saved()["default_provider"], "claude")
        self.screen.change(1)
        self.assertEqual(self.saved()["default_provider"], "agy")

    def test_a_single_installed_cli_has_nothing_to_pick(self) -> None:
        screen = settings_mod.SettingsScreen(self.config_dir, ("agy",))
        screen.cursor = [key for key, _label in settings_mod.screen_items(("agy",))].index("default_provider")
        screen.change(1)
        self.assertEqual(screen.message, "New provider: only agy is installed")
        self.assertFalse(self.config_dir.exists())

    def test_layout_says_it_applies_at_restart(self) -> None:
        self.item("layout")
        self.screen.change(1)
        self.assertEqual(self.saved()["layout"], "columns")
        self.assertEqual(self.screen.message, "layout: applies at desk-cli --restart")

    def test_accent_and_mascot_and_idle_settings_are_saved(self) -> None:
        self.item("accent")
        self.screen.change(1)
        self.assertEqual(self.saved()["accent"], "red")
        self.item("mascot")
        self.screen.change(1)
        self.assertEqual(self.saved()["mascot"], False)
        self.item("idle_ttl")
        self.screen.change(1)
        self.assertEqual(self.saved()["idle_ttl"], 10)  # 5 is the default: the next preset
        self.item("idle_cap")
        self.screen.change(1)
        self.assertEqual(self.saved()["idle_cap"], 8)

    def test_an_unreadable_file_is_kept_aside_and_the_screen_says_so(self) -> None:
        self.config_dir.mkdir(parents=True)
        (self.config_dir / desk_mod.CONFIG_FILE).write_text("{broken", encoding="utf-8")
        self.item("accent")
        self.screen.change(1)
        self.assertIn("kept as config.json.broken-", self.screen.message)
        self.assertEqual(self.saved(), {"accent": "red"})

    def test_a_save_failure_is_reported_not_raised(self) -> None:
        self.item("accent")
        with mock.patch.object(settings_mod, "write_config", side_effect=OSError(13, "Permission denied")):
            self.screen.change(1)
        self.assertEqual(self.screen.message, "could not save: Permission denied")

    def test_the_frame_shows_each_value_and_the_highlight_at_two_sizes(self) -> None:
        self.save({"layout": "bottom", "interval": 120, "accent": "red", "default_provider": "claude"})
        wide = ui.strip_ansi(settings_mod.render_settings(self.screen, 60, 19)).split("\n")
        self.assertEqual(len(wide), 18)  # fourteen rows, the Help row, a blank, the keys and the message
        self.assertTrue(wide[0].startswith("Layout") and "bottom" in wide[0] and "next start" in wide[0])
        self.assertIn("120 s", wide[1])
        self.assertIn("■ red", wide[3])
        self.assertIn("claude", wide[4])
        self.assertTrue(wide[7].startswith("Pin lifetime") and "always" in wide[7] and "new pins only" in wide[7])
        self.assertTrue(wide[9].startswith("Show full path") and "off" in wide[9])
        self.assertTrue(wide[10].startswith("Scrollbar") and "on" in wide[10])
        narrow = ui.strip_ansi(settings_mod.render_settings(self.screen, 38, 19)).split("\n")
        self.assertEqual(len(narrow), 18)
        self.assertTrue(all(len(line) <= 38 for line in narrow))
        self.assertIn("Esc Close", narrow[16])  # the fourteen rows, the Help row and the blank line come first

    def test_the_quota_rows_are_shown_only_for_the_installed_clis(self) -> None:
        both = [key for key, _label in settings_mod.screen_items(("agy", "claude"))]
        self.assertEqual(both[-2:], ["claude_quota", "agy_quota"])
        self.assertNotIn("agy_quota", [key for key, _label in settings_mod.screen_items(("claude",))])
        self.assertNotIn("claude_quota", [key for key, _label in settings_mod.screen_items(("agy",))])
        claude_desk = [key for key, _label in settings_mod.screen_items(("claude",), single=True)]
        self.assertEqual(claude_desk[-1], "claude_quota")  # a single-provider desk: no "New provider" row either
        self.assertNotIn("default_provider", claude_desk)

    def test_the_quota_rows_show_their_state_under_the_label(self) -> None:
        lines = ui.strip_ansi(settings_mod.render_settings(self.screen, 60, 30)).split("\n")
        self.assertTrue(lines[12].startswith("Claude quota hook") and lines[12].rstrip().endswith("off"), lines[12])
        self.assertTrue(lines[13].startswith("agy quota hook") and lines[13].rstrip().endswith("off"), lines[13])

    def test_a_quota_row_turns_the_hook_on_and_off_in_the_cli_settings_and_not_in_config_json(self) -> None:
        settings_file = Path(self.root) / "claude" / "settings.json"
        self.item("claude_quota")
        self.assertEqual(self.screen.values()["claude_quota"], "off")
        self.screen.change(1)
        self.assertEqual(json.loads(settings_file.read_text(encoding="utf-8"))["statusLine"],
                         {"type": "command", "command": statusline_mod.hook_command("claude")})
        self.assertEqual(self.screen.message, "Claude quota hook: on; restart claude to apply")
        self.assertEqual(self.screen.values()["claude_quota"], "on")
        self.assertFalse((self.config_dir / desk_mod.CONFIG_FILE).exists())  # the row saves nothing in config.json
        self.screen.change(1)
        self.assertEqual(json.loads(settings_file.read_text(encoding="utf-8")), {})
        self.assertEqual(self.screen.message, "Claude quota hook: off; restart claude to apply")

    def test_a_custom_or_unreadable_quota_hook_is_never_written_and_the_screen_gives_the_reason(self) -> None:
        settings_file = Path(self.root) / "claude" / "settings.json"
        settings_file.parent.mkdir(parents=True)
        text = '{"statusLine": {"type": "command", "command": "my-bar"}}'
        settings_file.write_text(text, encoding="utf-8")
        self.item("claude_quota")
        self.assertEqual(self.screen.values()["claude_quota"], "custom")
        self.screen.change(1)
        self.assertEqual(self.screen.message, "Claude quota hook: statusLine is set to another command; left as it is")
        self.assertEqual(settings_file.read_text(encoding="utf-8"), text)
        settings_file.write_text("{oops", encoding="utf-8")
        self.assertEqual(self.screen.values()["claude_quota"], "unreadable")
        self.screen.change(1)
        self.assertTrue(self.screen.message.startswith("Claude quota hook: ") and "is not valid JSON" in self.screen.message)
        self.assertEqual(settings_file.read_text(encoding="utf-8"), "{oops")

    def test_the_pin_lifetime_row_toggles_between_always_and_while_running_and_is_saved(self) -> None:
        self.item("pin_lifetime")
        self.assertEqual(self.screen.values()["pin_lifetime"], "always")  # the default: nothing saved yet
        self.screen.change(1)
        self.assertEqual(self.saved(), {"pin_lifetime": "running"})
        self.assertEqual(self.screen.values()["pin_lifetime"], "running")
        self.assertEqual(self.screen.message, "Pin lifetime: saved")
        self.screen.change(1)
        self.assertEqual(self.saved(), {"pin_lifetime": "always"})

    def test_a_pin_lifetime_value_that_is_not_known_reads_as_always(self) -> None:
        self.save({"pin_lifetime": "forever"})
        self.assertIsNone(desk_mod.read_settings(self.config_dir).pin_lifetime)
        self.assertEqual(self.screen.values()["pin_lifetime"], "always")

    def test_the_workspace_sort_row_cycles_recent_name_created_and_is_saved(self) -> None:
        self.item("workspace_sort")
        self.assertEqual(self.screen.values()["workspace_sort"], "recent")  # the default: nothing saved yet
        self.screen.change(1)
        self.assertEqual(self.saved(), {"workspace_sort": "name"})
        self.assertEqual(self.screen.message, "Workspace sort: saved")
        self.screen.change(1)
        self.assertEqual(self.saved(), {"workspace_sort": "created"})
        self.screen.change(1)
        self.assertEqual(self.saved(), {"workspace_sort": "recent"})

    def test_the_full_path_and_scrollbar_rows_toggle_and_are_saved(self) -> None:
        self.item("show_full_path")
        self.assertEqual(self.screen.values()["show_full_path"], False)  # the default: off, nothing saved yet
        self.screen.change(1)
        self.assertIs(self.saved()["show_full_path"], True)
        self.screen.change(1)
        self.assertIs(self.saved()["show_full_path"], False)
        self.item("scrollbar")
        self.assertEqual(self.screen.values()["scrollbar"], True)  # the default: on
        self.screen.change(1)
        self.assertIs(self.saved()["scrollbar"], False)
        self.assertEqual(self.screen.message, "Scrollbar: saved")
        self.assertIs(desk_mod.read_settings(self.config_dir).scrollbar, False)

    def test_the_auto_exit_row_is_off_by_default_and_saves_on_and_off(self) -> None:
        self.item("auto_exit")
        self.assertEqual(self.screen.values()["auto_exit"], False)  # the default: off, nothing saved yet
        self.screen.change(1)
        self.assertIs(self.saved()["auto_exit"], True)
        self.assertIs(desk_mod.read_settings(self.config_dir).auto_exit, True)
        self.assertIn("stops this desk", ui.strip_ansi(settings_mod.render_settings(self.screen, 90, 30)))
        self.screen.change(1)
        self.assertIs(self.saved()["auto_exit"], False)

    def test_an_auto_exit_value_that_is_not_a_boolean_reads_as_missing_and_stays_off(self) -> None:
        self.save({"auto_exit": "yes"})
        self.assertIsNone(desk_mod.read_settings(self.config_dir).auto_exit)
        self.assertEqual(self.screen.values()["auto_exit"], False)

    def test_a_scrollbar_value_that_is_not_a_boolean_reads_as_missing_and_stays_on(self) -> None:
        self.save({"scrollbar": "no"})
        self.assertIsNone(desk_mod.read_settings(self.config_dir).scrollbar)
        self.assertEqual(self.screen.values()["scrollbar"], True)

    def test_a_workspace_sort_value_that_is_not_known_reads_as_recent(self) -> None:
        self.save({"workspace_sort": "size"})
        self.assertIsNone(desk_mod.read_settings(self.config_dir).workspace_sort)
        self.assertEqual(self.screen.values()["workspace_sort"], "recent")

    def test_the_mascot_row_notes_that_it_is_for_columns_only(self) -> None:
        self.save({"layout": "bottom"})
        self.assertIn("columns only", ui.strip_ansi(settings_mod.render_settings(self.screen, 60, 14)))
        self.save({"layout": "columns"})
        self.assertNotIn("columns only", ui.strip_ansi(settings_mod.render_settings(self.screen, 60, 14)))

    def test_moves_stop_at_the_ends_and_a_click_maps_to_its_row(self) -> None:
        self.screen.move(-1)
        self.assertEqual(self.screen.cursor, 0)
        self.screen.move(99)
        self.assertEqual(self.screen.cursor, len(settings_mod.ITEMS))  # the Help row comes after the last setting
        self.assertEqual(settings_mod.row_index(2), 2)
        self.assertIsNone(settings_mod.row_index(len(settings_mod.ITEMS)))


class PrecedenceTests(ConfigTempMixin, unittest.TestCase):
    """A value named on the command line beats config.json; the pane commands carry only the named values."""

    def setUp(self) -> None:
        self.make_config_root()
        self.save({"interval": 120, "idle_ttl": 9, "idle_cap": 7, "default_provider": "claude", "layout": "columns"})

    def run_main(self, argv: list[str]) -> mock.Mock:
        launch = mock.Mock(return_value=True)
        with mock.patch.object(cli, "installed_provider_names", lambda: ["agy", "claude"]), \
                mock.patch.object(cli, "desk_cli_profile", functools.partial(desk_mod.desk_cli_profile, which=which_all)), \
                mock.patch.object(cli, "launch_tmux_workspace", launch), \
                mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True):
            cli.main(argv, desk="desk-cli")
        return launch

    def test_the_saved_values_apply_when_nothing_is_named(self) -> None:
        launch = self.run_main([])
        args = launch.call_args.args[0]
        self.assertEqual((args.interval, args.idle_ttl, args.idle_cap, args.provider), (120, 9, 7, "claude"))
        self.assertEqual(launch.call_args.kwargs["profile"].layout, "columns")
        self.assertEqual(args.given, frozenset())  # nothing named: the panes will read config.json themselves

    def test_a_value_named_on_the_command_line_wins_and_is_passed_to_the_panes(self) -> None:
        launch = self.run_main(["--interval", "30", "--provider", "agy", "--layout", "bottom"])
        args = launch.call_args.args[0]
        self.assertEqual(args.interval, 30)
        self.assertEqual(args.given, frozenset({"interval", "provider"}))
        self.assertEqual(launch.call_args.kwargs["profile"].layout, "bottom")
        self.assertEqual(cli._pane_value(args, "interval"), 30)
        self.assertIsNone(cli._pane_value(args, "idle_cap"))

    def test_the_parser_leaves_the_four_options_unset_for_desk_cli(self) -> None:
        parser = cli.build_parser(desk_cli=True)
        args = parser.parse_args([])
        self.assertEqual((args.interval, args.idle_ttl, args.idle_cap, args.provider), (None, None, None, None))
        self.assertEqual(cli.build_parser().parse_args([]).interval, None)  # every desk leaves them unset: config.json, else 60

    def test_the_layout_and_the_panes_argv_carry_the_workspace_settings(self) -> None:
        profile = desk_mod.desk_cli_profile(default="claude", which=which_all, layout="columns")
        command = tl.pane_shell_command(["--pane", "right"], profile=profile)
        self.assertTrue(command.endswith("--pane right --layout columns"))
        right = tl.right_args(Path("/s/a.json"), None, None, idle_ttl=None, idle_cap=None)
        self.assertNotIn("--interval", right)  # no value named: the pane reads config.json


class AppSettingsTests(ConfigTempMixin, unittest.TestCase):
    """A running desk re-reads config.json when its mtime changes; values named on the command line stay."""

    def setUp(self) -> None:
        self.make_config_root()
        self.devnull = os.open(os.devnull, os.O_RDONLY)
        self.addCleanup(os.close, self.devnull)
        self.profile = desk_mod.desk_cli_profile(default="agy", which=which_all)

    def make_app(self, explicit: frozenset = frozenset(), mode: str = "standalone", tmux=None, interval: float = 60.0) -> app_mod.App:
        return app_mod.App(interval=interval, fd=self.devnull, mode=mode, profile=self.profile, explicit=explicit,
                           pins_file=Path(self.root) / "pins.json", tmux=tmux)

    def test_a_saved_change_reaches_the_running_desk_without_a_restart(self) -> None:
        app = self.make_app()
        self.save({"interval": 120, "accent": "red", "mascot": False, "idle_cap": 2, "idle_ttl": 1, "default_provider": "claude"})
        app._sync_settings()
        self.assertEqual((app.interval, app.state.interval), (120, 120))
        self.assertEqual((app.idle_cap, app.idle_ttl), (2, 1.0))
        self.assertEqual((app.state.accent, app.state.labels.accent_sgr), ("red", "38;5;160"))
        self.assertEqual(app.state.provider_labels["claude"].accent_sgr, "38;5;160")
        self.assertFalse(app.state.mascot)
        self.assertEqual((app.state.new_provider, app.provider.name), ("claude", "claude"))

    def test_the_full_path_and_scrollbar_settings_reach_the_running_desk_at_once(self) -> None:
        app = self.make_app()
        self.assertEqual((app.state.show_full_path, app.state.scrollbar), (False, True))  # the defaults
        self.save({"show_full_path": True, "scrollbar": False})
        app._sync_settings()
        self.assertEqual((app.state.show_full_path, app.state.scrollbar), (True, False))

    def test_the_auto_exit_setting_reaches_the_running_desk_at_once(self) -> None:
        app = self.make_app()
        self.assertFalse(app.auto_exit)  # the default: off
        self.save({"auto_exit": True})
        app._sync_settings()
        self.assertTrue(app.auto_exit)

    def test_nothing_is_read_again_until_the_file_changes(self) -> None:
        app = self.make_app()
        self.save({"interval": 120})
        app._sync_settings()
        read_at = os.stat(self.config_dir / desk_mod.CONFIG_FILE)
        self.save({"interval": 300})
        os.utime(self.config_dir / desk_mod.CONFIG_FILE, ns=(read_at.st_atime_ns, read_at.st_mtime_ns))  # same mtime
        with mock.patch.object(app_mod, "read_settings", wraps=app_mod.read_settings) as read:
            app._sync_settings()
            read.assert_not_called()  # the file has not changed since the last pass
        os.utime(self.config_dir / desk_mod.CONFIG_FILE, ns=(10**18, 10**18))  # a new mtime, whatever the clock says
        app._sync_settings()
        self.assertEqual(app.interval, 300)

    def test_a_value_named_on_the_command_line_is_not_changed_by_the_file(self) -> None:
        app = self.make_app(explicit=frozenset({"interval", "provider"}), interval=30.0)
        self.save({"interval": 120, "idle_cap": 2, "default_provider": "claude"})
        app._sync_settings()
        self.assertEqual(app.interval, 30.0)  # named: the file does not change it
        self.assertEqual(app.idle_cap, 2)  # not named: the file applies
        self.assertEqual(app.state.new_provider, "agy")  # named provider stays the start value

    def test_an_accent_change_repaints_the_active_border_of_the_workspace(self) -> None:
        calls: list[list[str]] = []

        def runner(argv: list[str]) -> subprocess.CompletedProcess:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        tmux = tl.Tmux(runner=runner, names=desk_mod.DESK_CLI_TMUX)
        app = self.make_app(mode="left", tmux=tmux)
        self.save({"accent": "magenta"})
        app._sync_settings()
        border = [argv for argv in calls if "pane-active-border-style" in argv]
        self.assertEqual(len(border), 1)
        self.assertEqual(border[0][-1], "fg=colour169")

    def test_the_mascot_is_drawn_only_when_it_is_on(self) -> None:
        labels = get_provider("claude").labels
        state = ui.ViewState(labels=labels, bin_name="desk-cli", now=NOW, layout=desk_mod.LAYOUT_COLUMNS)
        self.assertIn(labels.brand_name, ui.strip_ansi(ui.render_pane("right", state, 40, 24)))
        state.mascot = False
        self.assertNotIn(labels.brand_name, ui.strip_ansi(ui.render_pane("right", state, 40, 24)))


class SettingsButtonTests(unittest.TestCase):
    """The Set pill: next to the collapse pill on the left pane's first row, and at the right end of the bottom pane."""

    def state(self, **kwargs) -> ui.ViewState:
        labels = get_provider("claude").labels
        return ui.ViewState(labels=labels, bin_name="desk-cli", now=NOW, settings_button=True, workspaces=["/w/one"],
                            new_provider="claude", desk_providers=("agy", "claude"), **kwargs)

    def test_the_left_pane_header_shows_the_pill_before_the_collapse_pill(self) -> None:
        frame = ui.strip_ansi(ui.render_pane("left", self.state(), 30, 6)).split("\n")
        self.assertEqual(frame[0], "desk-cli".ljust(22) + "[Set][«]")  # the title row carries both pills
        self.assertEqual(frame[ui.BUTTON_ROW].rstrip(), "Workspace: one [▼]")

    def test_a_click_on_the_pill_opens_settings_and_the_collapse_pill_still_collapses(self) -> None:
        state = self.state()
        hits = [ui.hit_test(state, 30, 6, x, 0, pane="left").kind for x in range(30)]
        self.assertEqual(hits[22:27], ["settings"] * 5)
        self.assertEqual(hits[27:30], ["collapse_left"] * 3)
        self.assertEqual(hits[0], "list_header")  # the title row, left of the pills
        self.assertEqual(ui.hit_test(state, 30, 6, 0, ui.BUTTON_ROW, pane="left").kind, "button")

    def test_the_pill_is_left_out_when_the_pane_is_too_narrow_for_it(self) -> None:
        state = self.state()
        frame = ui.strip_ansi(ui.render_pane("left", state, 12, 6)).split("\n")
        self.assertEqual(frame[0], "desk-cli [«]")
        self.assertNotIn("settings", [ui.hit_test(state, 12, 6, x, 0, pane="left").kind for x in range(12)])

    def test_the_agents_row_under_the_button_is_not_affected(self) -> None:
        state = self.state()
        self.assertEqual(ui.hit_test(state, 30, 6, 7, ui.AGENTS_ROW, pane="left"), ui.Hit("agents"))

    def test_the_bottom_list_pane_puts_the_settings_pill_before_its_collapse_pill(self) -> None:
        state = self.state(layout=desk_mod.LAYOUT_BOTTOM)
        first = ui.strip_ansi(ui.render_pane("left", state, 30, 12)).split("\n")[0]
        self.assertTrue(first.endswith("[Set][«]"), first)
        kinds = [ui.hit_test(state, 30, 12, x, 0, pane="left").kind for x in range(30)]
        self.assertEqual(kinds[22:27], ["settings"] * 5)
        self.assertEqual(kinds[27:30], ["collapse_left"] * 3)

    def test_the_columns_context_pane_has_no_settings_pill(self) -> None:
        state = self.state(layout=desk_mod.LAYOUT_COLUMNS)
        kinds = [ui.hit_test(state, 30, 6, x, 0, pane="right").kind for x in range(30)]
        self.assertNotIn("settings", kinds)

    def test_the_key_and_the_click_open_the_popup_on_a_tmux_workspace(self) -> None:
        calls: list[list[str]] = []

        def runner(argv: list[str]) -> subprocess.CompletedProcess:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp.name, "XDG_CACHE_HOME": tmp.name}):
            profile = desk_mod.desk_cli_profile(default="agy", which=which_all)
            fd = os.open(os.devnull, os.O_RDONLY)
            self.addCleanup(os.close, fd)
            app = app_mod.App(interval=60.0, fd=fd, mode="left", profile=profile,
                              tmux=tl.Tmux(runner=runner, names=desk_mod.DESK_CLI_TMUX), pins_file=Path(tmp.name) / "p.json")
            app._handle_key(",")
            app._handle_mouse(MouseEvent(button=0, col=74, row=1, pressed=True))  # column 73: the Set pill of an 80-column pane
        popups = [argv for argv in calls if argv[3:4] == ["display-popup"]]
        self.assertEqual(len(popups), 2)  # the key and the click
        for argv in popups:
            self.assertEqual(argv[4:11], ["-E", "-w", "90%", "-h", "90%", "-T", " Settings "])  # a share of the client: it fits a small one
            self.assertIn("--settings", argv[11])

    def test_standalone_desk_cli_only_says_where_settings_open(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp.name, "XDG_CACHE_HOME": tmp.name}):
            fd = os.open(os.devnull, os.O_RDONLY)
            self.addCleanup(os.close, fd)
            profile = desk_mod.desk_cli_profile(default="agy", which=which_all)
            app = app_mod.App(interval=60.0, fd=fd, profile=profile, pins_file=Path(tmp.name) / "p.json")
            app._handle_key(",")
        self.assertIn("tmux window", app.state.message)


if __name__ == "__main__":
    unittest.main()
