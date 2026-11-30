"""Runs the real tmux binary on a throwaway socket, with stub commands instead of agy-tui/agy."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_tui import tmux_launcher as tl  # noqa: E402
from agy_tui.active_state import read_active_state  # noqa: E402
from helpers import conv  # noqa: E402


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

    def start_with(self, conv_id: str) -> tl.WorkspacePanes:
        panes = tl.create_workspace(self.tmux, 120, 35, conv_id, str(Path.home()), self.state_path, 15)
        self.bridge = tl.TmuxBridge(self.tmux, self.state_path, panes.center)
        return panes

    def switch(self, conv_id: str) -> None:
        self.bridge.switch(conv(conv_id, str(Path.home()), title=f"Chat {conv_id}"), str(Path.home()), ["conv-a", "conv-b"])

    def centre_pane_id(self) -> str:
        return self.tmux.run("show-options", "-v", "-t", tl.SESSION_NAME, "@agy_center")

    def scrollback(self, pane_id: str) -> str:
        """The pane's full screen plus its history, as plain text."""
        return self.tmux.run("capture-pane", "-p", "-t", pane_id, "-S", "-")

    def wait_for_text(self, pane_id: str, text: str, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if text in self.scrollback(pane_id):
                return
            time.sleep(0.05)
        self.fail(f"{text!r} never appeared in pane {pane_id}")

    def main_window_id(self) -> str:
        return self.tmux.run("show-options", "-v", "-t", tl.SESSION_NAME, "@agy_win")

    def window_of(self, pane_id: str) -> str:
        return self.tmux.run("display-message", "-p", "-t", pane_id, "#{window_id}")

    def pane_pid(self, pane_id: str) -> int:
        return int(self.tmux.run("display-message", "-p", "-t", pane_id, "#{pane_pid}"))

    def window_option(self, name: str) -> str:
        return self.tmux.run("show-options", "-w", "-v", "-t", tl.SESSION_NAME, name)

    def session_pane_count(self) -> int:
        return len(self.tmux.run("list-panes", "-s", "-t", tl.SESSION_NAME, "-F", "#{pane_id}").splitlines())

    @staticmethod
    def process_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    def test_switching_keeps_the_previous_conversation_running_and_centres_the_new_one(self) -> None:
        panes = self.start_with("conv-a")
        conv_a_pid = self.pane_pid(panes.center)

        self.switch("conv-b")

        new_centre = self.centre_pane_id()
        self.assertNotEqual(new_centre, panes.center)
        self.assertEqual(read_active_state(self.state_path).conversation_id, "conv-b")
        self.assertEqual(self.bridge.center_pane, new_centre)
        self.assertEqual([row[2] for row in self.panes()], [31, 56, 31])
        self.assertEqual(self.panes()[1][0], new_centre)  # the middle column is the centre
        self.assertEqual(self.tmux.run("display-message", "-p", "-t", tl.SESSION_NAME, "#{pane_id}"), new_centre)
        self.assertNotEqual(self.window_of(panes.center), self.main_window_id())  # parked in a hidden window
        self.assertTrue(self.process_alive(conv_a_pid))
        self.assertEqual(self.pane_pid(panes.center), conv_a_pid)

    def test_switching_back_restores_the_same_pane_and_process(self) -> None:
        panes = self.start_with("conv-a")
        conv_a_pid = self.pane_pid(panes.center)
        self.switch("conv-b")
        self.switch("conv-a")

        self.assertEqual(self.centre_pane_id(), panes.center)
        self.assertEqual(self.pane_pid(panes.center), conv_a_pid)
        self.assertEqual([row[2] for row in self.panes()], [31, 56, 31])
        self.assertEqual(self.session_pane_count(), 4)  # three on screen plus conv-b, still running
        self.assertEqual(self.tmux.run("display-message", "-p", "-t", tl.SESSION_NAME, "#{pane_id}"), panes.center)

    def test_switching_works_in_zen_mode_and_the_status_hint_is_not_repeated(self) -> None:
        panes = self.start_with("conv-a")
        conv_a_pid = self.pane_pid(panes.center)
        tl.toggle_pane(self.tmux, "zen")
        self.assertEqual(len(self.panes()), 1)

        self.switch("conv-b")
        new_centre = self.centre_pane_id()
        self.assertEqual(self.panes(), [(new_centre, 0, 120, 0)])
        self.assertTrue(self.process_alive(conv_a_pid))

        self.switch("conv-a")
        self.assertEqual(self.centre_pane_id(), panes.center)
        self.assertEqual(self.pane_pid(panes.center), conv_a_pid)
        self.assertEqual(self.panes(), [(panes.center, 0, 120, 0)])

        self.assertEqual(self.window_option("window-status-format"), "")
        self.assertEqual(self.window_option("window-status-current-format"), tl.STATUS_HINT)
        status_left = self.tmux.run("show-options", "-v", "-t", tl.SESSION_NAME, "status-left")
        self.assertNotIn(tl.STATUS_HINT, status_left)

    def test_centre_pane_shows_only_the_conversation_it_was_switched_to(self) -> None:
        markers = {"conv-a": "MARKER_CONV_A", "conv-b": "MARKER_CONV_B"}

        def centre_command(args: list[str]) -> str:
            # Each conversation prints its own marker, then stays alive like a running agy.
            if "--conv" in args:
                return f"echo {markers[args[args.index('--conv') + 1]]}; sleep 300"
            return "sleep 300"

        with mock.patch.object(tl, "pane_shell_command", side_effect=centre_command):
            panes = self.start_with("conv-a")
            self.wait_for_text(panes.center, "MARKER_CONV_A")

            self.switch("conv-b")
            centre_b = self.centre_pane_id()
            self.wait_for_text(centre_b, "MARKER_CONV_B")
            screen_b = self.scrollback(centre_b)
            self.assertIn("MARKER_CONV_B", screen_b)
            self.assertNotIn("MARKER_CONV_A", screen_b)

            self.switch("conv-a")
            self.assertEqual(self.centre_pane_id(), panes.center)
            screen_a = self.scrollback(panes.center)
            self.assertIn("MARKER_CONV_A", screen_a)
            self.assertNotIn("MARKER_CONV_B", screen_a)

    def test_has_session_is_false_for_a_foreign_socket_name(self) -> None:
        other = tl.Tmux(socket=f"{self.socket}-other")
        self.assertFalse(other.has_session())

    def test_kill_workspace_and_cli_kill_stop_the_live_server(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, None, str(Path.home()), self.state_path, 15)
        self.assertTrue(self.tmux.has_session())
        self.assertTrue(tl.kill_workspace(self.tmux))
        self.assertFalse(self.tmux.has_session())
        self.assertFalse(tl.kill_workspace(self.tmux))

        tl.create_workspace(self.tmux, 120, 35, None, str(Path.home()), self.state_path, 15)
        bin_path = Path(__file__).resolve().parent.parent / "bin" / "agy-tui"
        first = subprocess.run(
            [sys.executable, str(bin_path), "--kill", "--tmux-socket", self.socket],
            capture_output=True, text=True, env=os.environ.copy(), check=False,
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("workspace stopped", first.stdout)
        self.assertFalse(self.tmux.has_session())

        second = subprocess.run(
            [sys.executable, str(bin_path), "--kill", "--tmux-socket", self.socket],
            capture_output=True, text=True, env=os.environ.copy(), check=False,
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("no running workspace", second.stdout)


if __name__ == "__main__":
    unittest.main()
