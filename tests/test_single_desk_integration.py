"""Real-tmux checks of desk-claude and desk-agy in the bottom layout: create, view, resume, toggle, resize, restore, the
``--toggle-pane`` command, and a columns workspace from before the layout option existed.

Each desk runs on its own private socket (``cad-test-<provider>-<pid>``) with a temporary ``TMUX_TMPDIR`` and XDG
directories, so no live desk server is touched. Pane commands are stubbed with ``sleep 300``.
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

from cli_agent_desk import desk as desk_mod  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.active_state import read_active_state  # noqa: E402
from cli_agent_desk.desk import LAYOUT_BOTTOM, LAYOUT_COLUMNS  # noqa: E402
from cli_agent_desk.models import ConversationSummary  # noqa: E402
from cli_agent_desk.providers import get_provider  # noqa: E402

CONV_ID = "abcdef12-3456-7890-abcd-ef1234567890"
REPO = Path(__file__).resolve().parent.parent


class SingleDeskTmuxChecks:
    """The checks, shared by both desks. Each concrete class sets ``provider``."""

    provider = ""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "tmux").mkdir()
        env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": str(self.root / "tmux"),
                                           "XDG_CONFIG_HOME": str(self.root / "config"),
                                           "XDG_CACHE_HOME": str(self.root / "cache")})
        env.start()
        self.addCleanup(env.stop)
        for name in ("TMUX", "TMUX_PANE", "CLI_AGENT_DESK_CLAUDE_IN_TMUX", "CLI_AGENT_DESK_AGY_IN_TMUX"):
            os.environ.pop(name, None)  # the shell may have inherited them from a desk

        self.profile = desk_mod.single_desk(get_provider(self.provider))
        self.socket = f"cad-test-{self.provider}-{os.getpid()}"
        self.tmux = tl.Tmux(socket=self.socket, names=self.profile.tmux)
        self.addCleanup(subprocess.run, ["tmux", "-L", self.socket, "kill-server"], capture_output=True, check=False)
        self.layout = self.root / "layout.json"
        self.state = self.root / "active.json"
        for stub in (mock.patch.object(tl, "pane_shell_command", side_effect=lambda args, **kw: "sleep 300"),
                     mock.patch.object(tl, "load_conversations", return_value=[])):
            stub.start()
            self.addCleanup(stub.stop)
        self.panes = tl.create_workspace(self.tmux, 120, 35, None, str(self.root), self.state, 15, self.layout,
                                         profile=self.profile, viewer=True)
        self.main = self.tmux.run("display-message", "-p", "-t", self.panes.center, "#{window_id}")

    # ----- helpers ---------------------------------------------------------

    def geometry(self) -> dict[str, tuple[int, int, int, int]]:
        """Pane id -> (left, top, width, height) for every pane of the main window."""
        out = self.tmux.run("list-panes", "-t", self.main, "-F", "#{pane_id} #{pane_left} #{pane_top} #{pane_width} #{pane_height}")
        return {pane: tuple(int(value) for value in rest) for pane, *rest in (line.split() for line in out.splitlines())}

    def option(self, name: str) -> str:
        return self.tmux.run("show-options", "-v", "-t", self.profile.tmux.session, name)

    def item(self) -> ConversationSummary:
        return ConversationSummary(
            conversation_id=CONV_ID, title="Single desk", preview="", step_count=3,
            last_modified_time=datetime.now(timezone.utc), workspace_path=str(self.root), project_id="",
            status="", parent_conversation_id="", provider=self.provider,
        )

    def bridge(self) -> tl.TmuxBridge:
        return tl.TmuxBridge(self.tmux, self.state, self.panes.center, profile=self.profile,
                             layout_path=self.layout, interval=15)

    # ----- tests -----------------------------------------------------------

    def test_built_as_a_full_width_strip_under_the_sidebar_and_centre(self) -> None:
        self.assertEqual(tl.read_workspace_meta(self.tmux).layout, LAYOUT_BOTTOM)
        geo = self.geometry()
        self.assertEqual(set(geo), {self.panes.left, self.panes.center, self.panes.right})
        self.assertEqual(geo[self.panes.left], (0, 0, 36, 32))
        self.assertEqual(geo[self.panes.center], (37, 0, 83, 32))
        self.assertEqual(geo[self.panes.right], (0, 33, 120, 2))

    def test_viewing_a_conversation_keeps_the_viewer_in_the_centre(self) -> None:
        self.bridge().switch(self.item(), str(self.root), [])
        self.assertEqual(tl.read_workspace_meta(self.tmux).center, self.panes.center)
        self.assertEqual(len(self.geometry()), 3)

    def test_resume_moves_the_cli_into_the_centre_and_parks_the_viewer(self) -> None:
        self.bridge().resume(self.item(), [])
        new_centre = tl.read_workspace_meta(self.tmux).center
        self.assertNotEqual(new_centre, self.panes.center)
        geo = self.geometry()
        self.assertNotIn(self.panes.center, geo)  # parked, not killed
        self.assertEqual(geo[new_centre][1:4], (0, 83, 32))
        self.assertEqual(geo[self.panes.right], (0, 33, 120, 2))
        self.assertEqual(read_active_state(self.state).conversation_id, CONV_ID)

    def test_the_right_strip_collapses_and_comes_back_at_its_height(self) -> None:
        tl.toggle_pane(self.tmux, "right")
        geo = self.geometry()
        self.assertNotIn(self.panes.right, geo)
        self.assertEqual(geo[self.panes.left][2:4], (36, 35))
        self.assertEqual(geo[self.panes.center][2:4], (83, 35))
        self.assertEqual(self.option("status"), "on")
        self.assertIn("Context ▲", self.option("status-right"))

        tl.toggle_pane(self.tmux, "right")
        geo = self.geometry()
        self.assertEqual(geo[self.panes.right], (0, 33, 120, 2))
        self.assertEqual(geo[self.panes.left][2], 36)
        self.assertEqual(self.option("status"), "off")

    def test_the_sidebar_collapses_with_the_strip_full_width_and_zen_round_trips(self) -> None:
        before = self.geometry()
        tl.toggle_pane(self.tmux, "left")
        geo = self.geometry()
        self.assertNotIn(self.panes.left, geo)
        self.assertEqual(geo[self.panes.center][2:4], (120, 32))
        self.assertEqual(geo[self.panes.right], (0, 33, 120, 2))
        tl.toggle_pane(self.tmux, "left")
        self.assertEqual(self.geometry(), before)

        tl.toggle_pane(self.tmux, "zen")
        self.assertEqual(set(self.geometry()), {self.panes.center})
        tl.toggle_pane(self.tmux, "zen")
        self.assertEqual(self.geometry(), before)

    def test_window_resize_refixes_the_strip_height_and_the_sidebar_width(self) -> None:
        self.tmux.run("resize-window", "-t", self.main, "-x", "100", "-y", "12")
        tl.apply_saved_tmux_widths(self.tmux, self.layout)
        geo = self.geometry()
        self.assertEqual(geo[self.panes.left][2], 30)
        self.assertEqual(geo[self.panes.center][2], 69)
        self.assertEqual(geo[self.panes.right][2:4], (100, 1))
        self.assertEqual(geo[self.panes.left][3] + 1 + geo[self.panes.right][3], 12)

        self.tmux.run("resize-window", "-t", self.main, "-x", "120", "-y", "35")
        tl.apply_saved_tmux_widths(self.tmux, self.layout)
        self.assertEqual(self.geometry()[self.panes.right][2:4], (120, 2))

    def test_killing_the_centre_brings_the_viewer_back_beside_the_sidebar(self) -> None:
        self.tmux.run("kill-pane", "-t", self.panes.center)
        self.assertTrue(tl.restore_centre(self.tmux, "sleep 300", self.layout))
        geo = self.geometry()
        self.assertEqual(len(geo), 3)
        self.assertEqual(geo[tl.read_workspace_meta(self.tmux).center][1:4], (0, 83, 32))
        self.assertEqual(geo[self.panes.right], (0, 33, 120, 2))

    def test_toggle_pane_command_runs_against_the_running_desk(self) -> None:
        bin_path = REPO / "bin" / self.profile.bin_name
        proc = subprocess.run([sys.executable, str(bin_path), "--provider", self.provider, "--toggle-pane", "right",
                               "--tmux-socket", self.socket], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(self.panes.right, self.geometry())

    def test_a_columns_workspace_from_before_the_layout_option_still_toggles(self) -> None:
        old = tl.Tmux(socket=f"{self.socket}-old", names=self.profile.tmux)
        self.addCleanup(subprocess.run, ["tmux", "-L", old.socket, "kill-server"], capture_output=True, check=False)
        panes = tl.create_workspace(old, 120, 35, None, str(self.root), self.root / "old-active.json", 15,
                                    self.root / "old-layout.json", viewer=False)  # no profile: the old columns desk
        old.run("set-option", "-u", "-t", self.profile.tmux.session, old.names.opt("layout"))  # written before the option
        self.assertEqual(tl.read_workspace_meta(old).layout, LAYOUT_COLUMNS)
        window = old.run("display-message", "-p", "-t", panes.center, "#{window_id}")

        def panes_shown() -> set[str]:
            return set(old.run("list-panes", "-t", window, "-F", "#{pane_id}").split())

        self.assertEqual(panes_shown(), {panes.left, panes.center, panes.right})
        tl.toggle_pane(old, "right")
        self.assertEqual(panes_shown(), {panes.left, panes.center})
        tl.toggle_pane(old, "right")
        self.assertEqual(panes_shown(), {panes.left, panes.center, panes.right})


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class ClaudeDeskTmuxTests(SingleDeskTmuxChecks, unittest.TestCase):
    provider = "claude"


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class AgyDeskTmuxTests(SingleDeskTmuxChecks, unittest.TestCase):
    provider = "agy"


if __name__ == "__main__":
    unittest.main()
