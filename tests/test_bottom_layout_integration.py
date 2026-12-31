"""Real-tmux checks of the bottom layout (desk-cli): build, resize, collapse, zen, sidebar drag, switch, viewer restore.

Runs on a private socket with a temporary ``TMUX_TMPDIR``, so no other tmux server is touched.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.active_state import read_active_state  # noqa: E402
from cli_agent_desk.desk import DESK_CLI_TMUX, LAYOUT_BOTTOM, desk_cli_profile  # noqa: E402
from cli_agent_desk.layout_store import read_layout  # noqa: E402
from cli_agent_desk.models import ConversationSummary  # noqa: E402

CONV_ID = "abcdef12-3456-7890-abcd-ef1234567890"


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class RealTmuxBottomLayoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": self._tmp.name})
        self._env.start()
        self.socket = f"desk-cli-bottom-{os.getpid()}"
        self.tmux = tl.Tmux(socket=self.socket, names=DESK_CLI_TMUX)
        self.profile = desk_cli_profile(which=lambda name: "/bin/x")
        self.layout = Path(self._tmp.name) / "layout.json"
        self.state = Path(self._tmp.name) / "active.json"
        stubs = [
            mock.patch.object(tl, "pane_shell_command", side_effect=lambda args, **kw: "sleep 300"),
            mock.patch.object(tl, "load_conversations", return_value=[]),
        ]
        for stub in stubs:
            stub.start()
            self.addCleanup(stub.stop)
        self.panes = tl.create_workspace(self.tmux, 120, 35, None, str(Path.home()), self.state, 15, self.layout,
                                         profile=self.profile, viewer=True)
        self.main = self.tmux.run("display-message", "-p", "-t", self.panes.center, "#{window_id}")

    def tearDown(self) -> None:
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True, check=False)
        self._env.stop()
        self._tmp.cleanup()

    # ----- helpers ---------------------------------------------------------

    def geometry(self) -> dict[str, tuple[int, int, int, int]]:
        """Pane id -> (left, top, width, height) for every pane of the main window."""
        out = self.tmux.run("list-panes", "-t", self.main, "-F", "#{pane_id} #{pane_left} #{pane_top} #{pane_width} #{pane_height}")
        return {pane: tuple(int(value) for value in rest) for pane, *rest in (line.split() for line in out.splitlines())}

    def option(self, name: str) -> str:
        return self.tmux.run("show-options", "-v", "-t", DESK_CLI_TMUX.session, name)

    def centre(self) -> str:
        return tl.read_workspace_meta(self.tmux).center

    # ----- tests -----------------------------------------------------------

    def test_built_as_a_full_width_strip_under_the_sidebar_and_centre(self) -> None:
        self.assertEqual(tl.read_workspace_meta(self.tmux).layout, LAYOUT_BOTTOM)
        geo = self.geometry()
        self.assertEqual(set(geo), {self.panes.left, self.panes.center, self.panes.right})
        self.assertEqual(geo[self.panes.left], (0, 0, 36, 32))
        self.assertEqual(geo[self.panes.center], (37, 0, 83, 32))
        self.assertEqual(geo[self.panes.right], (0, 33, 120, 2))

    def test_window_resize_refixes_the_strip_height_and_the_sidebar_width(self) -> None:
        self.tmux.run("resize-window", "-t", self.main, "-x", "100", "-y", "12")
        tl.apply_saved_tmux_widths(self.tmux, self.layout)
        geo = self.geometry()
        self.assertEqual(geo[self.panes.left][2], 30)
        self.assertEqual(geo[self.panes.center][2], 69)
        self.assertEqual(geo[self.panes.right][2:4], (100, 1))  # a short window gets one row
        self.assertEqual(geo[self.panes.left][3] + 1 + geo[self.panes.right][3], 12)

        self.tmux.run("resize-window", "-t", self.main, "-x", "120", "-y", "35")
        tl.apply_saved_tmux_widths(self.tmux, self.layout)
        self.assertEqual(self.geometry()[self.panes.right][2:4], (120, 2))

    def test_wide_window_gets_a_one_row_strip(self) -> None:
        for cols, rows in ((190, 1), (120, 2)):
            self.tmux.run("resize-window", "-t", self.main, "-x", str(cols), "-y", "46")
            tl.apply_saved_tmux_widths(self.tmux, self.layout)
            geo = self.geometry()
            self.assertEqual(geo[self.panes.right][2:4], (cols, rows))
            self.assertEqual(geo[self.panes.left][3] + 1 + rows, 46)

    def test_collapse_and_expand_the_strip_with_its_height_restored(self) -> None:
        tl.toggle_pane(self.tmux, "right")
        geo = self.geometry()
        self.assertNotIn(self.panes.right, geo)
        self.assertEqual(geo[self.panes.left][2:4], (36, 35))  # the top row takes the whole height
        self.assertEqual(geo[self.panes.center][2:4], (83, 35))
        self.assertEqual(self.option("status"), "on")
        self.assertIn("Context ▲", self.option("status-right"))

        tl.toggle_pane(self.tmux, "right")
        geo = self.geometry()
        self.assertEqual(geo[self.panes.right], (0, 33, 120, 2))
        self.assertEqual(geo[self.panes.left][2], 36)
        self.assertEqual(self.option("status"), "off")

    def test_zen_collapses_both_and_expanding_again_gives_the_same_layout(self) -> None:
        before = self.geometry()
        tl.toggle_pane(self.tmux, "zen")
        self.assertEqual(set(self.geometry()), {self.panes.center})
        self.assertEqual(self.geometry()[self.panes.center][2:4], (120, 35))
        tl.toggle_pane(self.tmux, "zen")
        self.assertEqual(self.geometry(), before)

    def test_collapsing_the_sidebar_keeps_the_strip_full_width(self) -> None:
        tl.toggle_pane(self.tmux, "left")
        geo = self.geometry()
        self.assertNotIn(self.panes.left, geo)
        self.assertEqual(geo[self.panes.center][2:4], (120, 32))
        self.assertEqual(geo[self.panes.right], (0, 33, 120, 2))

        tl.toggle_pane(self.tmux, "left")
        geo = self.geometry()
        self.assertEqual(geo[self.panes.left][2], 36)
        self.assertEqual(geo[self.panes.center][2], 83)
        self.assertEqual(geo[self.panes.right], (0, 33, 120, 2))

    def test_a_dragged_sidebar_border_is_saved_and_kept_through_a_window_resize(self) -> None:
        self.tmux.run("resize-pane", "-t", self.panes.left, "-x", "40")
        self.assertTrue(tl.save_current_tmux_widths(self.tmux, self.layout))
        saved = read_layout(self.layout)
        self.assertEqual(saved.left_width, 40)
        self.assertIsNone(saved.right_width)  # the strip's height is not kept

        self.tmux.run("resize-window", "-t", self.main, "-x", "100", "-y", "35")
        tl.apply_saved_tmux_widths(self.tmux, self.layout)
        geo = self.geometry()
        self.assertEqual((geo[self.panes.left][2], geo[self.panes.center][2], geo[self.panes.right][2]), (40, 59, 100))
        self.assertEqual(geo[self.panes.right][3], 2)

    def test_reset_puts_the_defaults_back_and_forgets_the_drag(self) -> None:
        self.tmux.run("resize-pane", "-t", self.panes.left, "-x", "40")
        tl.save_current_tmux_widths(self.tmux, self.layout)
        self.assertEqual(tl.reset_pane_widths(self.tmux, layout_path=self.layout), (36, 83, 120))
        self.assertEqual(self.geometry()[self.panes.left][2], 36)
        self.assertEqual(self.geometry()[self.panes.right][1:4], (33, 120, 2))
        self.assertFalse(self.layout.exists())

    def test_switching_conversations_puts_the_new_centre_in_the_same_place(self) -> None:
        item = ConversationSummary(
            conversation_id=CONV_ID, title="하단 패널 계획", preview="", step_count=3,
            last_modified_time=datetime.now(timezone.utc), workspace_path=str(Path.home()), project_id="",
            status="", parent_conversation_id="", provider="claude",
        )
        bridge = tl.TmuxBridge(self.tmux, self.state, self.panes.center, profile=self.profile,
                               layout_path=self.layout, interval=15)
        bridge.resume(item, [])

        new_centre = self.centre()
        self.assertNotEqual(new_centre, self.panes.center)
        geo = self.geometry()
        self.assertNotIn(self.panes.center, geo)  # the viewer was parked, not killed
        self.assertEqual(geo[new_centre][1:4], (0, 83, 32))
        self.assertEqual(geo[self.panes.left][2], 36)
        self.assertEqual(geo[self.panes.right], (0, 33, 120, 2))
        self.assertEqual(read_active_state(self.state).conversation_id, CONV_ID)

    def test_restore_puts_the_viewer_back_beside_the_sidebar(self) -> None:
        self.tmux.run("kill-pane", "-t", self.panes.center)
        self.assertTrue(tl.restore_centre(self.tmux, "sleep 300", self.layout))
        geo = self.geometry()
        self.assertEqual(len(geo), 3)
        self.assertEqual(geo[self.centre()][1:4], (0, 83, 32))
        self.assertEqual(geo[self.panes.left][2], 36)
        self.assertEqual(geo[self.panes.right], (0, 33, 120, 2))

    def test_restore_with_the_sidebar_hidden_puts_the_viewer_above_the_strip(self) -> None:
        tl.toggle_pane(self.tmux, "left")
        self.tmux.run("kill-pane", "-t", self.panes.center)
        self.assertTrue(tl.restore_centre(self.tmux, "sleep 300", self.layout))
        geo = self.geometry()
        self.assertEqual(geo[self.centre()], (0, 0, 120, 32))
        self.assertEqual(geo[self.panes.right], (0, 33, 120, 2))


if __name__ == "__main__":
    unittest.main()
