"""CLI: ``--provider`` selects the registry entry and reaches every object it builds; ``--tmux-socket`` is honoured."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import __main__ as cli  # noqa: E402
from cli_agent_desk import __version__  # noqa: E402
from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk import providers  # noqa: E402
from cli_agent_desk.active_state import default_state_path  # noqa: E402
from cli_agent_desk.providers.agy import AGY_TMUX  # noqa: E402
from test_provider_names import FAKE_TMUX, FakeProvider  # noqa: E402  (shared fake provider)
from helpers import skip_state_migration  # noqa: E402

setUpModule = skip_state_migration


class ProviderFlagTests(unittest.TestCase):
    def test_flag_defaults_to_the_registry_default(self) -> None:
        self.assertEqual(cli.build_parser().parse_args([]).provider, providers.DEFAULT_PROVIDER)

    def test_flag_choices_come_from_the_registry(self) -> None:
        with mock.patch.dict(providers._FACTORIES, {"fake": FakeProvider}):
            self.assertEqual(cli.build_parser().parse_args(["--provider", "fake"]).provider, "fake")
            err = io.StringIO()
            with redirect_stderr(err), self.assertRaises(SystemExit):
                cli.build_parser().parse_args(["--provider", "nope"])
        self.assertIn("invalid choice", err.getvalue())

    def test_unknown_provider_is_refused_before_anything_runs(self) -> None:
        err = io.StringIO()
        with mock.patch.object(cli, "App") as app, redirect_stderr(err), self.assertRaises(SystemExit):
            cli.main(["--standalone", "--provider", "nope"])
        app.assert_not_called()


class BinNameTests(unittest.TestCase):
    """Visible program name follows --provider; agy output stays exactly as before."""

    def _run_main(self, argv: list[str]) -> tuple[int | None, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code: int | None = None
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = cli.main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_version_names_the_selected_provider(self) -> None:
        self.assertEqual(self._run_main(["--version"]), (0, f"desk-agy {__version__}\n", ""))
        self.assertEqual(self._run_main(["--version", "--provider", "claude"]), (0, f"desk-claude {__version__}\n", ""))
        self.assertEqual(self._run_main(["--provider=claude", "--version"])[1], f"desk-claude {__version__}\n")

    def test_help_usage_names_the_selected_provider(self) -> None:
        code, out, _ = self._run_main(["--help", "--provider", "claude"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("usage: desk-claude "), out[:40])
        self.assertTrue(self._run_main(["--help"])[1].startswith("usage: desk-agy "))

    def test_wrapper_style_prepended_provider_gives_the_claude_name(self) -> None:
        # bin/desk-claude calls main(["--provider", "claude", *argv]); the name must come from that prefix.
        self.assertEqual(cli._bin_name_for(["--provider", "claude", "--version"]), "desk-claude")
        self.assertEqual(cli._bin_name_for(["--provider", "claude", "--provider", "agy"]), "desk-agy")

    def test_unknown_provider_falls_back_to_the_agy_name(self) -> None:
        self.assertEqual(cli._bin_name_for(["--provider", "nope"]), "desk-agy")
        self.assertEqual(cli._bin_name_for([]), "desk-agy")

    def test_messages_use_the_selected_provider_name(self) -> None:
        with mock.patch.object(cli, "tmux_available", return_value=False):
            self.assertEqual(self._run_main(["--kill", "--provider", "claude"])[2], "desk-claude: tmux is not installed\n")
            self.assertEqual(self._run_main(["--kill"])[2], "desk-agy: tmux is not installed\n")

    def test_pane_re_invocation_still_runs_the_agy_wrapper(self) -> None:
        # The visible name changed; what a pane executes did not.
        self.assertEqual(tl.self_command()[-1].rsplit("/", 1)[-1], "desk-agy")

    def test_pane_re_invocation_runs_the_selected_providers_wrapper(self) -> None:
        from cli_agent_desk.providers.claude import ClaudeProvider

        claude = ClaudeProvider()
        self.assertEqual(tl.self_command(claude)[-1].rsplit("/", 1)[-1], "desk-claude")
        self.assertIn("/bin/desk-claude", tl.pane_shell_command(["--pane", "right"], claude))
        self.assertIn("/bin/desk-claude", tl.toggle_command("%1", "desk-claude", claude))
        self.assertEqual(tl.self_command(providers.get_provider())[-1].rsplit("/", 1)[-1], "desk-agy")

    def test_a_provider_without_a_wrapper_falls_back_to_the_agy_wrapper(self) -> None:
        self.assertFalse((tl.project_root() / "bin" / FakeProvider.bin_name).exists())
        self.assertEqual(tl.self_command(FakeProvider())[-1].rsplit("/", 1)[-1], "desk-agy")

    def test_help_shows_the_default_provider_of_the_launcher_that_was_run(self) -> None:
        self.assertIn("(default: claude)", self._run_main(["--provider", "claude", "--help"])[1])
        self.assertIn("(default: agy)", self._run_main(["--help"])[1])

    def test_workspace_errors_name_the_selected_provider(self) -> None:
        from cli_agent_desk.providers.claude import CLAUDE_TMUX

        silent = tl.Tmux(runner=lambda argv: subprocess.CompletedProcess(argv, 0, "", ""), names=CLAUDE_TMUX)
        with self.assertRaises(tl.TmuxError) as raised:
            tl.read_workspace_meta(silent)
        self.assertIn("start the workspace with desk-claude", str(raised.exception))
        self.assertNotIn("agy", str(raised.exception))

    def test_non_tty_refusals_name_the_selected_provider(self) -> None:
        from cli_agent_desk.providers.claude import ClaudeProvider

        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        with tempfile.TemporaryDirectory() as tmp:
            provider = ClaudeProvider(claude_dir=Path(tmp) / "c", state_dir=Path(tmp) / "s", quota_path=Path(tmp) / "q")
            with self.assertRaises(SystemExit) as app_exit:
                app_mod.App(provider=provider, fd=read_fd).run()
        self.assertEqual(str(app_exit.exception), "desk-claude needs an interactive terminal; use --once for a static frame")

    def test_header_names_the_selected_provider(self) -> None:
        from cli_agent_desk.providers.claude import CLAUDE_LABELS
        from cli_agent_desk.ui import ViewState, render_screen

        claude_frame = render_screen(ViewState(bin_name="desk-claude", labels=CLAUDE_LABELS), 120, 8)
        self.assertIn(f" desk-claude {__version__}", claude_frame.splitlines()[0])
        self.assertNotIn("agy", claude_frame)
        self.assertIn(f" desk-agy {__version__}", render_screen(ViewState(), 120, 8).splitlines()[0])


class TmuxSocketTests(unittest.TestCase):
    def _left_pane_bridge(self, *extra: str):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        argv = ["--pane", "left", "--center-pane", "%1", "--state-file", str(Path(tmp.name) / "a.json"), *extra]
        with mock.patch.object(cli, "App") as app, mock.patch.object(cli, "_run", return_value=0):
            self.assertEqual(cli.main(argv), 0)
        return app.call_args.kwargs

    def test_left_pane_bridge_uses_the_tmux_socket_option(self) -> None:
        # Regression: the bridge used to be built with Tmux(), ignoring --tmux-socket.
        kwargs = self._left_pane_bridge("--tmux-socket", "my-sock")
        self.assertEqual(kwargs["bridge"].tmux.socket, "my-sock")

    def test_left_pane_bridge_falls_back_to_the_provider_socket(self) -> None:
        kwargs = self._left_pane_bridge()
        self.assertEqual(kwargs["bridge"].tmux.socket, AGY_TMUX.socket)
        self.assertEqual(kwargs["bridge"].tmux.names, AGY_TMUX)

    def test_kill_and_toggle_use_the_socket_option(self) -> None:
        with mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "kill_workspace", return_value=False) as kill_fn:
            cli.main(["--kill", "--tmux-socket", "my-sock"])
        self.assertEqual(kill_fn.call_args[0][0].socket, "my-sock")

    def test_missing_tmux_warns_and_sets_standalone_notice(self) -> None:
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"CLI_AGENT_DESK_CLAUDE_IN_TMUX": ""}), \
                mock.patch.object(cli, "tmux_available", return_value=False), \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True), \
                mock.patch.object(cli, "_migrate_state"), \
                mock.patch.object(cli, "App") as app, \
                mock.patch.object(cli, "_run", return_value=0), \
                redirect_stderr(err):
            self.assertEqual(cli.main(["--provider", "claude"]), 0)
        self.assertIn("tmux is not installed", err.getvalue())
        self.assertIn("install tmux", app.call_args.kwargs.get("initial_notice", ""))

    def test_explicit_standalone_does_not_warn_about_tmux(self) -> None:
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"CLI_AGENT_DESK_CLAUDE_IN_TMUX": ""}), \
                mock.patch.object(cli, "tmux_available", return_value=False), \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True), \
                mock.patch.object(cli, "_migrate_state"), \
                mock.patch.object(cli, "App") as app, \
                mock.patch.object(cli, "_run", return_value=0), \
                redirect_stderr(err):
            self.assertEqual(cli.main(["--standalone", "--provider", "claude"]), 0)
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("initial_notice", app.call_args.kwargs)

    def test_app_initial_notice_stays_visible_across_sync(self) -> None:
        app = app_mod.App(fd=0, initial_notice="tmux not found")
        app._sync()
        self.assertEqual(app.state.message, "tmux not found")


class ProviderPassThroughTests(unittest.TestCase):
    def test_a_selected_provider_reaches_the_app_bridge_and_default_paths(self) -> None:
        with mock.patch.dict(providers._FACTORIES, {"fake": FakeProvider}), \
                mock.patch.object(cli, "App") as app, mock.patch.object(cli, "_run", return_value=0):
            cli.main(["--pane", "left", "--center-pane", "%1", "--provider", "fake"])
        kwargs = app.call_args.kwargs
        self.assertIsInstance(kwargs["provider"], FakeProvider)
        self.assertEqual(kwargs["bridge"].provider.name, "fake")
        self.assertEqual(kwargs["bridge"].tmux.socket, FAKE_TMUX.socket)
        self.assertEqual(kwargs["state_path"], default_state_path(FakeProvider()))

    def test_gtk_child_receives_a_non_default_provider(self) -> None:
        from cli_agent_desk import gtk_host as gh

        with mock.patch.dict(providers._FACTORIES, {"fake": FakeProvider}), \
                mock.patch.object(gh, "launch_gtk_host", return_value=0) as launch:
            cli.main(["--gtk", "--provider", "fake"])
        self.assertIn("--provider", launch.call_args.kwargs["app_args"])
        self.assertEqual(launch.call_args.kwargs["app_args"][-1], "fake")

    def test_gtk_child_args_stay_empty_for_the_default_provider(self) -> None:
        from cli_agent_desk import gtk_host as gh

        with mock.patch.object(gh, "launch_gtk_host", return_value=0) as launch:
            cli.main(["--gtk"])
        self.assertEqual(launch.call_args.kwargs["app_args"], [])


if __name__ == "__main__":
    unittest.main()
