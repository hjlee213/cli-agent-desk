"""Composer on a real tmux server: paste delivery, copy-mode exit, pinning through switches and side toggles.

The centre pane runs a tiny raw-mode receiver instead of ``agy``, so the bytes tmux
delivers can be checked exactly. Pane commands are stubbed the same way as the other
integration tests, so no ``agy`` binary is ever started.
"""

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

from agy_tui import composer as cp  # noqa: E402
from agy_tui import tmux_launcher as tl  # noqa: E402
from helpers import conv  # noqa: E402

# Enables bracketed paste, then records the bytes it receives up to and including Enter.
RECEIVER = r'''
import os, sys, termios, tty
out = sys.argv[1]
fd = 0
attrs = termios.tcgetattr(fd)
tty.setraw(fd)
sys.stdout.write("\x1b[?2004h")
sys.stdout.flush()
open(out + ".ready", "w").close()
buf = b""
while not buf.endswith(b"\r"):
    chunk = os.read(fd, 1024)
    if not chunk:
        break
    buf += chunk
termios.tcsetattr(fd, termios.TCSADRAIN, attrs)
with open(out, "wb") as handle:
    handle.write(buf)
# Stay alive so the pane still exists for the test's follow-up queries.
import time
time.sleep(60)
'''


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class RealTmuxComposerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": self._tmp.name})
        self._env.start()
        self.socket = f"agy-tui-composer-{os.getpid()}"
        self.tmux = tl.Tmux(socket=self.socket)
        self.dir = Path(self._tmp.name)
        self.state_path = self.dir / "active.json"
        stubs = [
            mock.patch.object(tl, "pane_shell_command", side_effect=lambda args, **kw: "sleep 300"),
            mock.patch.object(tl, "load_conversations", return_value=[]),
        ]
        for stub in stubs:
            stub.start()
            self.addCleanup(stub.stop)
        self.panes = tl.create_workspace(self.tmux, 120, 35, None, str(Path.home()), self.state_path, 15)
        self.bridge = tl.TmuxBridge(self.tmux, self.state_path, self.panes.center)
        self.script = self.dir / "receiver.py"
        self.script.write_text(RECEIVER)

    def tearDown(self) -> None:
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True, check=False)
        self._env.stop()
        self._tmp.cleanup()

    # ----- helpers ---------------------------------------------------------

    def start_receiver(self, name: str) -> tuple[str, Path]:
        """A pane in the session running the receiver, made the live centre; returns (pane id, output file)."""
        out = self.dir / f"{name}.bin"
        pane = self.tmux.run("new-window", "-d", "-t", tl.SESSION_NAME, "-n", name, "-P", "-F", "#{pane_id}",
                             f"{sys.executable} -I {self.script} {out}")
        self.tmux.run("set-option", "-t", tl.SESSION_NAME, "@agy_center", pane)
        deadline = time.monotonic() + 5.0
        while not (self.dir / f"{name}.bin.ready").exists():
            if time.monotonic() > deadline:
                self.fail("receiver never enabled bracketed paste")
            time.sleep(0.02)
        return pane, out

    def wait_for_file(self, path: Path, timeout: float = 5.0) -> bytes:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists() and path.stat().st_size:
                return path.read_bytes()
            time.sleep(0.02)
        self.fail(f"{path} was never written")

    def in_mode(self, pane: str) -> str:
        return self.tmux.run("display-message", "-p", "-t", pane, "#{pane_in_mode}")

    def session_panes(self) -> set[str]:
        return set(self.tmux.run("list-panes", "-t", tl.SESSION_NAME, "-F", "#{pane_id}").split())

    def switch(self, conv_id: str) -> None:
        self.bridge.switch(conv(conv_id, str(Path.home()), title=f"Chat {conv_id}"), str(Path.home()),
                           [f"conv-{n}" for n in range(10)])

    # ----- send_prompt_to_center -------------------------------------------

    def test_prompt_is_pasted_in_brackets_and_submitted_with_enter(self) -> None:
        pane, out = self.start_receiver("centre-a")
        cp.send_prompt_to_center(self.tmux, "hello\nworld", submit_delay=0.05)
        self.assertEqual(self.wait_for_file(out), b"\x1b[200~hello\nworld\x1b[201~\r")

    def test_a_centre_in_copy_mode_is_returned_to_normal_before_the_paste(self) -> None:
        pane, out = self.start_receiver("centre-b")
        self.tmux.run("copy-mode", "-t", pane)
        self.assertEqual(self.in_mode(pane), "1")
        cp.send_prompt_to_center(self.tmux, "after scroll", submit_delay=0.05)
        self.assertEqual(self.in_mode(pane), "0")
        self.assertEqual(self.wait_for_file(out), b"\x1b[200~after scroll\x1b[201~\r")

    def test_the_users_own_paste_buffers_are_left_exactly_as_they_were(self) -> None:
        self.tmux.run("set-buffer", "-b", "user-keep", "users own text")
        self.tmux.run("set-buffer", "default-style text")
        before = self.tmux.run("list-buffers", "-F", "#{buffer_name} #{buffer_size}")
        pane, out = self.start_receiver("centre-c")
        cp.send_prompt_to_center(self.tmux, "composer text", submit_delay=0.05)
        self.wait_for_file(out)
        self.assertEqual(self.tmux.run("list-buffers", "-F", "#{buffer_name} #{buffer_size}"), before)
        self.assertEqual(self.tmux.run("show-buffer", "-b", "user-keep"), "users own text")
        self.assertNotIn("agy-composer", self.tmux.run("list-buffers", "-F", "#{buffer_name}"))

    def test_the_send_lands_in_the_centre_that_is_current_at_send_time(self) -> None:
        first, first_out = self.start_receiver("centre-d")
        cp.send_prompt_to_center(self.tmux, "to first", submit_delay=0.05)
        self.wait_for_file(first_out)
        second, second_out = self.start_receiver("centre-e")
        cp.send_prompt_to_center(self.tmux, "to second", submit_delay=0.05)
        self.assertEqual(self.wait_for_file(second_out), b"\x1b[200~to second\x1b[201~\r")
        self.assertNotEqual(first, second)

    # ----- layout ----------------------------------------------------------

    def test_hiding_and_showing_the_composer_on_a_live_session(self) -> None:
        composer = self.panes.composer
        self.assertIn(composer, self.session_panes())
        tl.toggle_pane(self.tmux, "composer")
        self.assertNotIn(composer, self.session_panes())
        self.assertEqual(self.tmux.run("show-options", "-v", "-t", tl.SESSION_NAME, "@agy_composer_h"), "5")
        tl.toggle_pane(self.tmux, "composer")
        self.assertIn(composer, self.session_panes())
        self.assertEqual(self.tmux.run("display-message", "-p", "-t", composer, "#{pane_height}"), "5")
        self.assertEqual(
            self.tmux.run("display-message", "-p", "-t", composer, "#{pane_left}"),
            self.tmux.run("display-message", "-p", "-t", self.panes.center, "#{pane_left}"),
        )

    def test_expanding_a_side_pane_keeps_the_composer_under_the_centre_and_side_full_height(self) -> None:
        tl.toggle_pane(self.tmux, "left")
        tl.toggle_pane(self.tmux, "left")
        fmt = "#{pane_left} #{pane_top} #{pane_width} #{pane_height}"
        left = self.tmux.run("display-message", "-p", "-t", self.panes.left, fmt).split()
        centre = self.tmux.run("display-message", "-p", "-t", self.panes.center, fmt).split()
        composer = self.tmux.run("display-message", "-p", "-t", self.panes.composer, fmt).split()
        self.assertEqual(left[3], "35")  # the sidebar runs the full window height
        self.assertEqual(composer[0], centre[0])
        self.assertEqual(composer[2], centre[2])
        self.assertGreater(int(composer[1]), int(centre[1]))

    def test_a_switch_leaves_the_composer_pinned_under_the_new_centre(self) -> None:
        self.switch("conv-a")
        new_centre = self.tmux.run("show-options", "-v", "-t", tl.SESSION_NAME, "@agy_center")
        self.assertNotEqual(new_centre, self.panes.center)
        self.assertIn(self.panes.composer, self.session_panes())
        fmt = "#{pane_left} #{pane_top}"
        centre = self.tmux.run("display-message", "-p", "-t", new_centre, fmt).split()
        composer = self.tmux.run("display-message", "-p", "-t", self.panes.composer, fmt).split()
        self.assertEqual(composer[0], centre[0])
        self.assertGreater(int(composer[1]), int(centre[1]))

    def test_a_hidden_composer_survives_conversation_switching_and_eviction(self) -> None:
        tl.toggle_pane(self.tmux, "composer")
        composer_pid = self.tmux.run("display-message", "-p", "-t", self.panes.composer, "#{pane_pid}")
        for n in range(tl.MAX_BG_CONVERSATIONS + 2):  # enough background panes to force eviction
            self.switch(f"conv-{n}")
        self.assertIn(self.panes.composer, self.tmux.run(
            "list-panes", "-a", "-F", "#{pane_id}").split())
        self.assertEqual(self.tmux.run("display-message", "-p", "-t", self.panes.composer, "#{pane_dead}"), "0")
        self.assertEqual(self.tmux.run("display-message", "-p", "-t", self.panes.composer, "#{pane_pid}"), composer_pid)


if __name__ == "__main__":
    unittest.main()
