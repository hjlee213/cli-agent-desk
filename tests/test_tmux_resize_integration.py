"""Real-tmux checks for pane resizing: borders really move, and reset restores 26/48/26."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_tui import tmux_launcher as tl  # noqa: E402
from agy_tui.app import App  # noqa: E402
from agy_tui.ui import ViewState  # noqa: E402


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class RealTmuxResizeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": self._tmp.name})
        self._env.start()
        self.socket = f"agy-tui-resize-{os.getpid()}"
        self.tmux = tl.Tmux(socket=self.socket)
        stubs = [
            mock.patch.object(tl, "pane_shell_command", side_effect=lambda args, **kw: "sleep 300"),
            mock.patch.object(tl, "load_conversations", return_value=[]),
        ]
        for stub in stubs:
            stub.start()
            self.addCleanup(stub.stop)
        self.panes = tl.create_workspace(self.tmux, 120, 35, None, str(Path.home()),
                                         Path(self._tmp.name) / "active.json", 15)

    def tearDown(self) -> None:
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True, check=False)
        self._env.stop()
        self._tmp.cleanup()

    def widths(self) -> dict[str, int]:
        """Column widths; the composer shares the centre's column, so it is left out."""
        out = self.tmux.run("list-panes", "-t", tl.SESSION_NAME, "-F", "#{pane_id} #{pane_width}")
        widths = {pane: int(width) for pane, width in (line.split() for line in out.splitlines())}
        widths.pop(self.panes.composer, None)
        return widths

    def test_fresh_workspace_is_at_the_default_widths(self) -> None:
        widths = self.widths()
        self.assertEqual(
            (widths[self.panes.left], widths[self.panes.center], widths[self.panes.right]),
            (31, 56, 31),
        )

    def test_resize_left_pane_to_the_right_widens_it(self) -> None:
        self.tmux.resize_pane(self.panes.left, "R", 5)
        widths = self.widths()
        self.assertEqual(widths[self.panes.left], 36)
        self.assertEqual(sum(widths.values()) + 2, 120)

    def test_resize_right_pane_to_the_left_widens_the_monitor(self) -> None:
        self.tmux.resize_pane(self.panes.right, "L", 3)
        widths = self.widths()
        self.assertEqual(widths[self.panes.right], 34)
        self.assertEqual(widths[self.panes.left], 31)

    def test_reset_restores_the_default_proportions(self) -> None:
        self.tmux.resize_pane(self.panes.left, "R", 5)
        self.tmux.resize_pane(self.panes.right, "R", 2)
        left, centre, right = tl.reset_pane_widths(self.tmux, total_cols=120)
        widths = self.widths()
        self.assertEqual((left, centre, right), (31, 56, 31))
        self.assertEqual(
            (widths[self.panes.left], widths[self.panes.center], widths[self.panes.right]),
            (31, 56, 31),
        )

    def test_app_brackets_and_equals_drive_the_live_panes(self) -> None:
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        app = App(interval=15.0, fd=slave, mode="left", tmux=self.tmux)
        app.state = ViewState()
        with mock.patch.dict(os.environ, {"TMUX_PANE": self.panes.left}):
            app._handle_key("]")
            app._handle_key("]")
        self.assertEqual(self.widths()[self.panes.left], 37)
        with mock.patch.dict(os.environ, {"TMUX_PANE": self.panes.left}):
            app._handle_key("=")
        widths = self.widths()
        self.assertEqual(widths[self.panes.left], 31)
        self.assertEqual(widths[self.panes.center], 56)
        self.assertIn("reset", app.state.message)


if __name__ == "__main__":
    unittest.main()
