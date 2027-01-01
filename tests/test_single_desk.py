"""desk-claude and desk-agy as desks with a profile: their own config.json, settings screen, bottom layout, viewer and pins.

Everything runs with XDG directories in a temporary root, and agy's class-level directories are patched, because
``AgyProvider`` reads them at import time. Tmux is faked here; the real-tmux checks are in ``test_single_desk_integration``.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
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
from cli_agent_desk.app import App  # noqa: E402
from cli_agent_desk.models import ConversationSummary  # noqa: E402
from cli_agent_desk.providers import get_provider  # noqa: E402
from cli_agent_desk.providers.agy import AgyProvider  # noqa: E402
from helpers import skip_state_migration  # noqa: E402

setUpModule = skip_state_migration
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


class DeskRootTests(unittest.TestCase):
    """XDG directories in a temporary root; agy's import-time directories point into it too."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config_root = self.root / "config"
        # A private tmux socket directory: nothing these tests run can reach a desk's live server.
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config_root), "XDG_CACHE_HOME": str(self.root / "cache"),
                                           "TMUX_TMPDIR": str(self.root / "tmux")})
        env.start()
        self.addCleanup(env.stop)
        for name in ("TMUX", "TMUX_PANE", "CLI_AGENT_DESK_CLAUDE_IN_TMUX", "CLI_AGENT_DESK_AGY_IN_TMUX", "CLI_AGENT_DESK_CLI_IN_TMUX"):
            os.environ.pop(name, None)  # the shell may have inherited them from a desk
        for attr, value in (("config_dir", self.config_root / "cli-agent-desk" / "agy"),
                            ("state_dir", self.root / "cache" / "cli-agent-desk" / "agy")):
            patch = mock.patch.object(AgyProvider, attr, value)
            patch.start()
            self.addCleanup(patch.stop)

    def config_dir(self, name: str) -> Path:
        return get_provider(name).config_dir

    def save(self, name: str, changes: dict) -> None:
        desk_mod.write_config(self.config_dir(name), changes)

    def run_main(self, argv: list[str]) -> mock.Mock:
        """Run the launcher with the workspace start stubbed; returns the stub, which holds the args and profile."""
        launch = mock.Mock(return_value=True)
        with mock.patch.object(cli, "launch_tmux_workspace", launch), \
                mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True):
            cli.main(argv)
        return launch

    def app(self, profile: desk_mod.DeskProfile, mode: str = "standalone", tmux: tl.Tmux | None = None,
            bridge: object = None) -> App:
        fd = os.open(os.devnull, os.O_RDWR)
        self.addCleanup(os.close, fd)
        return App(interval=15.0, fd=fd, mode=mode, profile=profile, tmux=tmux, bridge=bridge,
                   state_path=self.root / "active.json", pins_file=self.root / "pins.json")


class SingleDeskProfileTests(DeskRootTests):
    def test_each_desk_keeps_its_names_and_directories_and_gains_the_desk_cli_features(self) -> None:
        for name in ("claude", "agy"):
            with self.subTest(name=name):
                provider = get_provider(name)
                profile = desk_mod.single_desk(provider)
                self.assertEqual((profile.bin_name, profile.tmux), (provider.bin_name, provider.tmux))
                self.assertEqual((profile.state_dir, profile.config_dir), (provider.state_dir, provider.config_dir))
                self.assertEqual(profile.providers.keys(), {name})
                self.assertEqual((profile.single, profile.multi, profile.viewer), (True, False, True))
                self.assertEqual((profile.layout, profile.accent), (desk_mod.LAYOUT_BOTTOM, desk_mod.BRAND_ACCENT))

    def test_the_settings_file_of_each_desk_is_in_its_own_config_directory(self) -> None:
        self.assertEqual(self.config_dir("claude"), self.config_root / "cli-agent-desk" / "claude")
        self.assertEqual(self.config_dir("agy"), self.config_root / "cli-agent-desk" / "agy")

    def test_an_unset_desk_starts_bottom_with_its_brand_colour(self) -> None:
        for name in ("claude", "agy"):
            with self.subTest(name=name):
                launch = self.run_main(["--provider", name])
                profile = launch.call_args.kwargs["profile"]
                self.assertEqual((profile.layout, profile.accent), ("bottom", desk_mod.BRAND_ACCENT))
                args = launch.call_args.args[0]
                self.assertEqual(args.given, frozenset({"provider"}))  # nothing else named: the panes read config.json

    def test_each_desks_own_config_json_is_read_and_the_other_desk_is_not_touched(self) -> None:
        self.save("claude", {"accent": "red", "layout": "columns", "default_provider": "agy", "interval": 120})
        launch = self.run_main(["--provider", "claude"])
        profile = launch.call_args.kwargs["profile"]
        self.assertEqual((profile.layout, profile.accent), ("columns", "red"))  # default_provider is a desk-cli key: ignored here
        self.assertEqual(launch.call_args.args[0].interval, 120)
        self.assertFalse(self.config_dir("agy").exists())
        launch = self.run_main(["--provider", "agy"])
        self.assertEqual(launch.call_args.kwargs["profile"].layout, "bottom")

    def test_a_layout_named_on_the_command_line_beats_the_saved_one(self) -> None:
        self.save("agy", {"layout": "columns"})
        profile = self.run_main(["--provider", "agy", "--layout", "bottom"]).call_args.kwargs["profile"]
        self.assertEqual(profile.layout, "bottom")
        profile = self.run_main(["--provider", "agy"]).call_args.kwargs["profile"]
        self.assertEqual(profile.layout, "columns")

    def test_the_single_desk_does_not_switch_provider_from_config(self) -> None:
        profile = desk_mod.single_desk(get_provider("claude"))
        self.save("claude", {"default_provider": "agy"})
        app = self.app(profile, mode="left")
        app._sync_settings()
        self.assertEqual(app.provider.name, "claude")
        self.assertEqual(app.state.new_provider, "claude")


class SingleDeskSettingsTests(DeskRootTests):
    def screen(self, name: str) -> settings_mod.SettingsScreen:
        return settings_mod.SettingsScreen(self.config_dir(name), (name,), single=True)

    def test_a_single_desk_has_no_new_provider_row_and_offers_its_brand_colour_first(self) -> None:
        screen = self.screen("claude")
        keys = [key for key, _label in screen.items()]
        self.assertNotIn("default_provider", keys)
        self.assertEqual(settings_mod._options("accent", ("claude",), True)[0], desk_mod.BRAND_ACCENT)
        self.assertEqual(screen.values()["accent"], desk_mod.BRAND_ACCENT)
        screen.cursor = keys.index("accent")
        screen.change(1)  # brand is the first choice, so the next step is the first colour
        self.assertEqual(desk_mod.read_config(self.config_dir("claude"))["accent"], "green")

    def test_both_single_desks_keep_the_idle_reclaim_row_as_their_own_panes_age_by_it(self) -> None:
        # agy reports status times (reports_status_since is True), so its parked panes age out like claude's do
        for name in ("claude", "agy"):
            with self.subTest(name=name):
                self.assertIn("idle_ttl", [key for key, _label in self.screen(name).items()])

    def test_a_restart_only_setting_names_the_desk_that_restarts(self) -> None:
        screen = self.screen("agy")
        screen.cursor = 0  # layout
        screen.change(1)
        self.assertEqual(screen.message, "layout: applies at desk-agy --restart")

    def test_the_settings_flag_opens_the_screen_of_its_own_desk(self) -> None:
        with mock.patch.object(cli, "run_settings", return_value=0) as run, \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True):
            self.assertEqual(cli.main(["--provider", "claude", "--settings"]), 0)
        run.assert_called_once_with(self.config_dir("claude"), ["claude"], True)

    def test_the_comma_key_opens_the_popup_on_a_single_desk(self) -> None:
        commands: list[list[str]] = []

        def runner(argv: list[str]) -> subprocess.CompletedProcess:
            commands.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        profile = desk_mod.single_desk(get_provider("agy"))
        app = self.app(profile, mode="left", tmux=tl.Tmux(runner=runner, names=profile.tmux))
        app._handle_key(",")
        popup = [argv for argv in commands if "display-popup" in argv]
        self.assertEqual(len(popup), 1)
        self.assertIn("--settings", popup[0][-1])
        self.assertIn("desk-agy", popup[0][-1])
        self.assertTrue(app.state.settings_button)

    def test_the_set_button_is_drawn_on_the_list_pane_of_a_single_desk(self) -> None:
        profile = desk_mod.single_desk(get_provider("claude"))
        app = self.app(profile, mode="right")
        self.assertIn(ui.SETTINGS_PILL, ui.render_pane("left", app.state, 160, 2))  # the hint row needs the room first
        self.assertNotIn(ui.SETTINGS_PILL, ui.render_pane("right", app.state, 120, 2))


class SingleDeskPinTests(DeskRootTests):
    def test_a_pin_notice_names_the_desk_that_runs_the_conversation_elsewhere(self) -> None:
        profile = desk_mod.single_desk(get_provider("agy"))
        no_panes = tl.Tmux(runner=lambda argv: subprocess.CompletedProcess(argv, 0, "", ""), names=profile.tmux)
        app = self.app(profile, mode="left", tmux=no_panes)
        item = ConversationSummary(conversation_id="g1", title="Agy talk", preview="", step_count=1,
                                   last_modified_time=NOW, workspace_path=str(self.root), project_id="",
                                   status="", parent_conversation_id="", provider="agy", is_alive=True)
        app._toggle_pin(item)
        self.assertEqual(app.state.message, "pinned: running outside desk-agy")


class SingleDeskViewerTests(DeskRootTests):
    class RecordingBridge:
        def __init__(self) -> None:
            self.switched: list[tuple] = []

        def owns_centre(self, pane: str) -> bool:
            return True

        def switch(self, item, workspace, known_ids, provider=None) -> None:
            self.switched.append((item, workspace, provider))

    def test_new_from_the_viewer_starts_the_desks_own_provider(self) -> None:
        for name in ("claude", "agy"):
            with self.subTest(name=name), mock.patch.dict(os.environ, {"TMUX_PANE": "%7"}):
                bridge = self.RecordingBridge()
                app = self.app(desk_mod.single_desk(get_provider(name)), mode="center", bridge=bridge)
                app._handle_key("n")
                self.assertEqual(bridge.switched[-1][0:1], (None,))
                self.assertEqual(bridge.switched[-1][2], name)


class SingleDeskCommandTests(DeskRootTests):
    def test_restart_kill_and_once_use_the_desks_own_socket(self) -> None:
        for name in ("claude", "agy"):
            with self.subTest(name=name):
                with mock.patch.object(cli, "kill_workspace", return_value=True) as kill, \
                        mock.patch.object(cli, "tmux_available", return_value=True), redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(["--provider", name, "--kill"]), 0)
                self.assertEqual(kill.call_args.args[0].socket, get_provider(name).tmux.socket)
                out = io.StringIO()
                with redirect_stdout(out), mock.patch.object(app_mod, "load_conversations", return_value=[]), \
                        mock.patch.object(app_mod, "load_quota", return_value=None):
                    self.assertEqual(cli.main(["--provider", name, "--once", "--cols", "120", "--rows", "35"]), 0)
                self.assertEqual(len(out.getvalue().splitlines()), 35)  # the standalone frame fills the terminal

    def test_the_centre_runner_hands_the_centre_back_to_the_viewer_of_either_desk(self) -> None:
        for name in ("claude", "agy"):
            with self.subTest(name=name):
                with mock.patch.object(cli, "run_center_runner", return_value=0) as runner:
                    cli.main(["--provider", name, "--center-runner", "--back-to-viewer", "--conv", "c1", "--cwd", str(self.root)])
                self.assertIsNotNone(runner.call_args.kwargs["after_exit"])


if __name__ == "__main__":
    unittest.main()
