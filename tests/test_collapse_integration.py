"""Real-tmux checks for collapsing side panes: break/join, widths, status bar, zen, bindings and the CLI."""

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

BIN = Path(__file__).resolve().parent.parent / "bin" / "agy-tui"


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class RealTmuxCollapseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": self._tmp.name})
        self._env.start()
        self.socket = f"agy-tui-collapse-{os.getpid()}"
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
        self.main = self.tmux.run("display-message", "-p", "-t", self.panes.center, "#{window_id}")

    def tearDown(self) -> None:
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True, check=False)
        self._env.stop()
        self._tmp.cleanup()

    # ----- helpers ---------------------------------------------------------

    def visible(self) -> dict[str, int]:
        """Widths of the on-screen columns; the composer shares the centre's column, so it is left out."""
        out = self.tmux.run("list-panes", "-t", self.main, "-F", "#{pane_id} #{pane_width}")
        widths = {pane: int(width) for pane, width in (line.split() for line in out.splitlines())}
        widths.pop(self.panes.composer, None)
        return widths

    def status(self) -> str:
        return self.tmux.run("show-options", "-v", "-t", tl.SESSION_NAME, "status")

    def option(self, name: str) -> str:
        return self.tmux.run("show-options", "-v", "-t", tl.SESSION_NAME, name)

    def toggle(self, target: str) -> None:
        tl.toggle_pane(self.tmux, target)

    def total_ok(self, widths: dict[str, int], total: int = 120) -> None:
        self.assertEqual(sum(widths.values()) + len(widths) - 1, total, widths)

    # ----- tests -----------------------------------------------------------

    def test_metadata_and_status_bar_are_set_up(self) -> None:
        self.assertEqual(self.option("@agy_win"), self.main)
        self.assertEqual(self.option("@agy_left"), self.panes.left)
        self.assertEqual(self.option("@agy_center"), self.panes.center)
        self.assertEqual(self.option("@agy_right"), self.panes.right)
        self.assertEqual(self.option("@agy_left_w"), "31")
        self.assertEqual(self.option("@agy_right_w"), "31")
        self.assertEqual(self.status(), "off")

    def test_collapse_left_moves_the_pane_out_and_gives_centre_the_space(self) -> None:
        self.toggle("left")
        widths = self.visible()
        self.assertNotIn(self.panes.left, widths)
        self.assertEqual(widths, {self.panes.center: 88, self.panes.right: 31})
        self.total_ok(widths)
        self.assertEqual(self.option("@agy_left_w"), "31")
        self.assertEqual(self.option("@agy_win"), self.main)  # the main window stays the visible one
        self.assertEqual(self.status(), "on")
        self.assertIn("◀ Sidebar", self.option("status-left"))

    def test_hidden_pane_process_keeps_running(self) -> None:
        self.toggle("left")
        dead = self.tmux.run("list-panes", "-a", "-F", "#{pane_id} #{pane_dead}")
        self.assertIn(f"{self.panes.left} 0", dead.splitlines())

    def test_expand_restores_the_widths_and_status_goes_back_off(self) -> None:
        self.toggle("left")
        self.toggle("left")
        self.assertEqual(self.visible(), {self.panes.left: 31, self.panes.center: 56, self.panes.right: 31})
        self.assertEqual(self.status(), "off")
        self.assertEqual(self.tmux.run("display-message", "-p", "-t", self.panes.center, "#{pane_active}"), "1")

    def test_collapse_and_expand_right(self) -> None:
        self.toggle("right")
        self.assertEqual(self.visible(), {self.panes.left: 31, self.panes.center: 88})
        self.assertIn("Context ▶", self.option("status-right"))
        self.toggle("right")
        self.assertEqual(self.visible(), {self.panes.left: 31, self.panes.center: 56, self.panes.right: 31})

    def test_zen_collapses_then_expands_both(self) -> None:
        self.toggle("zen")
        self.assertEqual(self.visible(), {self.panes.center: 120})
        self.assertEqual(self.status(), "on")
        self.toggle("zen")
        self.assertEqual(self.visible(), {self.panes.left: 31, self.panes.center: 56, self.panes.right: 31})
        self.assertEqual(self.status(), "off")

    def test_centre_gets_everything_when_both_sides_are_hidden(self) -> None:
        self.toggle("left")
        self.toggle("right")
        self.assertEqual(self.visible(), {self.panes.center: 120})

    def test_bogus_saved_width_is_clamped_on_a_live_session(self) -> None:
        self.toggle("left")
        self.tmux.run("set-option", "-t", tl.SESSION_NAME, "@agy_left_w", "300")
        self.toggle("left")
        widths = self.visible()
        self.assertLessEqual(widths[self.panes.left], 120 - 31 - 2 - tl.CENTER_MIN)
        self.assertEqual(widths[self.panes.right], 31)
        self.assertGreaterEqual(widths[self.panes.center], tl.CENTER_MIN)
        self.total_ok(widths)

    def test_bindings_are_installed_on_the_private_socket(self) -> None:
        keys = self.tmux.run("list-keys", "-T", "root")
        for key in ("F2", "M-1", "F3", "M-2", "F4", "M-0", "MouseDown1StatusLeft", "MouseDown1StatusRight"):
            self.assertIn(key, keys)
        self.assertIn(f"--toggle-pane zen --tmux-socket {self.socket}", keys)
        self.assertIn(f"--toggle-pane left --tmux-socket {self.socket}", keys)

    def test_cli_toggle_runs_against_the_running_session(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(BIN), "--toggle-pane", "right", "--tmux-socket", self.socket],
            capture_output=True, text=True, env=os.environ.copy(), check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(self.panes.right, self.visible())

    def test_cli_reports_a_missing_workspace_without_crashing(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(BIN), "--toggle-pane", "left", "--tmux-socket", f"{self.socket}-none"],
            capture_output=True, text=True, env=os.environ.copy(), check=False,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("agy-tui:", proc.stderr)


if __name__ == "__main__":
    unittest.main()
