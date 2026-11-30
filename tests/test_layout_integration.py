"""Real-tmux checks for persisted pane widths: saved widths reach a fresh session, `=` clears them."""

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
from agy_tui.layout_store import SavedLayout, read_layout, write_layout  # noqa: E402


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class RealTmuxLayoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": self._tmp.name})
        self._env.start()
        self.socket = f"agy-tui-layout-{os.getpid()}"
        self.tmux = tl.Tmux(socket=self.socket)
        self.layout = Path(self._tmp.name) / "agy-tui" / "layout.json"
        self.state = Path(self._tmp.name) / "active.json"
        stub = mock.patch.object(tl, "pane_shell_command", side_effect=lambda args, **kw: "sleep 300")
        stub.start()
        self.addCleanup(stub.stop)

    def tearDown(self) -> None:
        self.kill_server()
        self._env.stop()
        self._tmp.cleanup()

    def kill_server(self) -> None:
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True, check=False)

    def start(self) -> tl.WorkspacePanes:
        """A fresh session using the saved layout, as a relaunch would."""
        return tl.create_workspace(self.tmux, 120, 35, None, str(Path.home()), self.state, 15, self.layout)

    def widths(self) -> dict[str, int]:
        """Column widths; the composer shares the centre's column, so it is left out."""
        out = self.tmux.run("list-panes", "-t", tl.SESSION_NAME, "-F", "#{pane_id} #{pane_width}")
        widths = {pane: int(width) for pane, width in (line.split() for line in out.splitlines())}
        composer = self.tmux.run("show-options", "-v", "-t", tl.SESSION_NAME, "@agy_composer")
        widths.pop(composer, None)
        return widths

    def pane_width(self, pane: str) -> int:
        return self.widths()[pane]

    def test_saved_widths_are_applied_to_a_fresh_session(self) -> None:
        write_layout(SavedLayout(left_width=36, right_width=30), self.layout)
        panes = self.start()
        widths = self.widths()
        self.assertEqual((widths[panes.left], widths[panes.center], widths[panes.right]), (36, 52, 30))

    def test_a_keyboard_resize_in_the_sidebar_persists_into_the_next_session(self) -> None:
        panes = self.start()
        app = App(interval=15.0, fd=self._slave(), mode="left", tmux=self.tmux, layout_path=self.layout,
                  state_path=self.state)
        with mock.patch.dict(os.environ, {"TMUX_PANE": panes.left}):
            app._handle_key("]")
        self.assertEqual(self.pane_width(panes.left), 34)
        self.assertEqual(read_layout(self.layout), SavedLayout(left_width=34, right_width=31))

        self.kill_server()
        restarted = self.start()
        widths = self.widths()
        self.assertEqual((widths[restarted.left], widths[restarted.right]), (34, 31))
        self.assertEqual(widths[restarted.center], 120 - 34 - 31 - 2)

    def test_a_border_drag_is_picked_up_by_the_pane_sync(self) -> None:
        panes = self.start()
        app = App(interval=15.0, fd=self._slave(), mode="left", tmux=self.tmux, layout_path=self.layout,
                  state_path=self.state)
        with mock.patch.object(App, "_size", lambda _app: (self.pane_width(panes.left), 30)):
            app._sync()  # records the current width; nothing is written yet
            self.assertFalse(self.layout.exists())
            # The user drags the border: tmux resizes the sidebar just as `resize-pane -x` does.
            self.tmux.run("resize-pane", "-t", panes.left, "-x", "38")
            app._sync()
        self.assertEqual(read_layout(self.layout), SavedLayout(left_width=38, right_width=31))

    def test_equals_clears_the_saved_layout_and_defaults_return(self) -> None:
        write_layout(SavedLayout(left_width=40, right_width=35), self.layout)
        panes = self.start()
        app = App(interval=15.0, fd=self._slave(), mode="right", tmux=self.tmux, layout_path=self.layout,
                  state_path=self.state)
        with mock.patch.dict(os.environ, {"TMUX_PANE": panes.left}):
            app._handle_key("=")
        widths = self.widths()
        self.assertEqual((widths[panes.left], widths[panes.center], widths[panes.right]), (31, 56, 31))
        self.assertFalse(self.layout.exists())

        self.kill_server()
        fresh = self.start()
        widths = self.widths()
        self.assertEqual((widths[fresh.left], widths[fresh.center], widths[fresh.right]), (31, 56, 31))

    def test_equals_stays_a_reset_when_the_pane_syncs_before_and_after(self) -> None:
        write_layout(SavedLayout(left_width=40, right_width=35), self.layout)
        panes = self.start()
        app = App(interval=15.0, fd=self._slave(), mode="left", tmux=self.tmux, layout_path=self.layout,
                  state_path=self.state)
        with mock.patch.object(App, "_size", lambda _app: (self.pane_width(panes.left), 30)), \
                mock.patch.dict(os.environ, {"TMUX_PANE": panes.left}):
            app._sync()  # records the sidebar width before the reset
            app._handle_key("=")
            self.assertFalse(self.layout.exists())
            app._sync()  # the reset moved the sidebar; that must not be saved back
        self.assertFalse(self.layout.exists())
        widths = self.widths()
        self.assertEqual((widths[panes.left], widths[panes.center], widths[panes.right]), (31, 56, 31))

    def test_saved_widths_survive_small_launch_followed_by_window_maximize(self) -> None:
        write_layout(SavedLayout(left_width=41, right_width=34), self.layout)
        panes = tl.create_workspace(self.tmux, 80, 24, None, str(Path.home()), self.state, 15, self.layout)
        # 80 columns clamps (41, 34) down to (29, 20, 29); then the terminal maximizes to 180x46.
        self.tmux.run("set-option", "-w", "-t", tl.SESSION_NAME, "window-size", "manual")
        self.tmux.run("resize-window", "-t", tl.SESSION_NAME, "-x", "180", "-y", "46")
        app = App(interval=15.0, fd=self._slave(), mode="left", tmux=self.tmux, layout_path=self.layout,
                  state_path=self.state)
        with mock.patch.object(App, "_size", lambda _app: (self.pane_width(panes.left), 46)):
            app._sync()
        widths = self.widths()
        self.assertEqual((widths[panes.left], widths[panes.center], widths[panes.right]), (41, 103, 34))
        self.assertEqual(read_layout(self.layout), SavedLayout(left_width=41, right_width=34))

    def _slave(self) -> int:
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        return slave


if __name__ == "__main__":
    unittest.main()
