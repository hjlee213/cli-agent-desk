"""Runs the real tmux binary on a throwaway socket, with stub commands instead of agy-tui/agy."""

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

from agy_tui import tmux_launcher as tl  # noqa: E402
from agy_tui.active_state import read_active_state  # noqa: E402
from agy_tui.data import ConversationSummary  # noqa: E402


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class RealTmuxWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        # Private tmux socket dir so this never collides with a user's tmux server.
        self._env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": self._tmp.name})
        self._env.start()
        self.socket = f"agy-tui-test-{os.getpid()}"
        self.tmux = tl.Tmux(socket=self.socket)
        self.state_path = Path(self._tmp.name) / "active.json"
        stubs = [
            mock.patch.object(tl, "pane_shell_command", side_effect=lambda args: "sleep 300"),
            mock.patch.object(tl, "load_conversations", return_value=[]),
        ]
        for stub in stubs:
            stub.start()
            self.addCleanup(stub.stop)

    def tearDown(self) -> None:
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True, check=False)
        self._env.stop()
        self._tmp.cleanup()

    def panes(self) -> list[tuple[str, int, int, int]]:
        out = self.tmux.run("list-panes", "-t", tl.SESSION_NAME, "-F",
                            "#{pane_id} #{pane_left} #{pane_width} #{pane_dead}")
        rows = []
        for line in out.splitlines():
            pane_id, left, width, dead = line.split()
            rows.append((pane_id, int(left), int(width), int(dead)))
        return sorted(rows, key=lambda row: row[1])

    def test_no_session_before_creation(self) -> None:
        self.assertFalse(self.tmux.has_session())

    def test_three_panes_have_the_brief_widths_at_120_columns(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, None, str(Path.home()), self.state_path, 15)
        panes = self.panes()
        self.assertEqual([p[2] for p in panes], [31, 56, 31])
        self.assertEqual([p[1] for p in panes], [0, 32, 89])  # separators sit at columns 31 and 88
        self.assertEqual(sum(p[2] for p in panes) + 2, 120)
        self.assertTrue(all(p[3] == 0 for p in panes))  # none has exited

    def test_session_options_are_applied_on_the_private_socket(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, None, str(Path.home()), self.state_path, 15)
        self.assertEqual(self.tmux.run("show-options", "-t", tl.SESSION_NAME, "-v", "mouse"), "on")
        self.assertEqual(self.tmux.run("show-options", "-t", tl.SESSION_NAME, "-v", "status"), "off")
        self.assertEqual(self.tmux.run("show-options", "-s", "-v", "escape-time"), "10")

    def test_ensure_workspace_is_idempotent_on_a_live_session(self) -> None:
        self.assertTrue(tl.ensure_workspace(self.tmux, 120, 35, 15, self.state_path))
        self.assertTrue(self.tmux.has_session())
        self.assertFalse(tl.ensure_workspace(self.tmux, 120, 35, 15, self.state_path))
        self.assertEqual(len(self.panes()), 3)

    def test_bridge_respawns_the_centre_pane_and_records_the_switch(self) -> None:
        panes = tl.create_workspace(self.tmux, 120, 35, None, str(Path.home()), self.state_path, 15)
        bridge = tl.TmuxBridge(self.tmux, self.state_path, panes.center)
        target = ConversationSummary(
            conversation_id="target-1",
            title="Switched chat",
            preview="",
            step_count=1,
            last_modified_time=datetime(2026, 11, 30, tzinfo=timezone.utc),
            workspace_path=str(Path.home()),
            project_id="",
            status="",
            parent_conversation_id="",
        )
        bridge.switch(target, str(Path.home()), ["target-1"])
        state = read_active_state(self.state_path)
        self.assertEqual(state.conversation_id, "target-1")
        self.assertEqual(state.title, "Switched chat")
        still = {row[0]: row for row in self.panes()}
        self.assertEqual(len(still), 3)
        self.assertEqual(still[panes.center][3], 0)  # respawned, not dead
        self.assertEqual(self.tmux.run("display-message", "-p", "-t", panes.center, "#{pane_id}"), panes.center)

    def test_has_session_is_false_for_a_foreign_socket_name(self) -> None:
        other = tl.Tmux(socket=f"{self.socket}-other")
        self.assertFalse(other.has_session())


if __name__ == "__main__":
    unittest.main()
