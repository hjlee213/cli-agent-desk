"""CLI: ``--provider`` selects the registry entry and reaches every object it builds; ``--tmux-socket`` is honoured."""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_tui import __main__ as cli  # noqa: E402
from agy_tui import providers  # noqa: E402
from agy_tui.active_state import default_state_path  # noqa: E402
from agy_tui.providers.agy import AGY_TMUX  # noqa: E402
from test_provider_names import FAKE_TMUX, FakeProvider  # noqa: E402  (shared fake provider)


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
        from agy_tui import gtk_host as gh

        with mock.patch.dict(providers._FACTORIES, {"fake": FakeProvider}), \
                mock.patch.object(gh, "launch_gtk_host", return_value=0) as launch:
            cli.main(["--gtk", "--provider", "fake"])
        self.assertIn("--provider", launch.call_args.kwargs["agy_tui_args"])
        self.assertEqual(launch.call_args.kwargs["agy_tui_args"][-1], "fake")

    def test_gtk_child_args_stay_empty_for_the_default_provider(self) -> None:
        from agy_tui import gtk_host as gh

        with mock.patch.object(gh, "launch_gtk_host", return_value=0) as launch:
            cli.main(["--gtk"])
        self.assertEqual(launch.call_args.kwargs["agy_tui_args"], [])


if __name__ == "__main__":
    unittest.main()
