"""Runs the real tmux binary on a throwaway socket, with stub commands instead of desk-agy/agy."""

from __future__ import annotations

import fcntl
import itertools
import os
import pty
import select
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import pins as pins_mod  # noqa: E402
from cli_agent_desk import shortcuts as sc  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.active_state import read_active_state  # noqa: E402
from cli_agent_desk.providers.base import RUN_BUSY, RUN_IDLE, LiveSession  # noqa: E402
from helpers import conv  # noqa: E402


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class RealTmuxWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        # Private tmux socket dir so this never collides with a user's tmux server; the pins file of each test is its own.
        self._env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": self._tmp.name,
                                                 "XDG_CONFIG_HOME": str(Path(self._tmp.name) / "config")})
        self._env.start()
        self.socket = f"desk-agy-test-{os.getpid()}"
        self.tmux = tl.Tmux(socket=self.socket)
        self.state_path = Path(self._tmp.name) / "active.json"
        stubs = [
            mock.patch.object(tl, "pane_shell_command", side_effect=lambda args, **kw: "sleep 300"),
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

    def test_f1_is_bound_to_the_shortcut_popup_on_the_real_server(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, None, str(Path.home()), self.state_path, 15)
        line = next(each for each in self.tmux.run("list-keys", "-T", "root").splitlines() if " F1 " in each)
        self.assertIn("display-popup", line)  # the command is stubbed here; test_shortcuts checks it names --shortcuts

    def test_the_focused_pane_has_its_role_on_the_real_server(self) -> None:
        panes = tl.create_workspace(self.tmux, 120, 35, None, str(Path.home()), self.state_path, 15)
        for pane, role in ((panes.left, sc.LEFT), (panes.center, sc.CLI), (panes.right, sc.RIGHT)):
            self.tmux.run("select-pane", "-t", pane)
            self.assertEqual(tl.focused_pane_role(self.tmux), role)

    def test_a_viewer_centre_is_named_center_on_the_real_server(self) -> None:
        panes = tl.create_workspace(self.tmux, 120, 35, None, str(Path.home()), self.state_path, 15, viewer=True)
        self.tmux.run("select-pane", "-t", panes.center)
        self.assertEqual(tl.focused_pane_role(self.tmux), sc.CENTER)

    def test_three_panes_have_the_brief_widths_at_120_columns(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, None, str(Path.home()), self.state_path, 15)
        panes = self.panes()
        self.assertEqual(self.column_widths(), [31, 56, 31])
        self.assertEqual(len(panes), 3)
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
        self.assertEqual(len(self.panes()), 3)  # left, centre and right; nothing stacked under the centre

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

    def column_widths(self) -> list[int]:
        """Left, centre and right widths in screen order."""
        return [row[2] for row in self.panes()]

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
        self.assertEqual(self.column_widths(), [31, 56, 31])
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
        self.assertEqual(self.column_widths(), [31, 56, 31])
        self.assertEqual(self.session_pane_count(), 4)  # three on screen plus conv-b, still running
        self.assertEqual(self.tmux.run("display-message", "-p", "-t", tl.SESSION_NAME, "#{pane_id}"), panes.center)

    def test_switching_works_in_zen_mode_and_the_status_hint_is_not_repeated(self) -> None:
        panes = self.start_with("conv-a")
        conv_a_pid = self.pane_pid(panes.center)
        tl.toggle_pane(self.tmux, "zen")
        self.assertEqual({row[0] for row in self.panes()}, {panes.center})

        self.switch("conv-b")
        new_centre = self.centre_pane_id()
        self.assertEqual({row[0] for row in self.panes()}, {new_centre})
        self.assertTrue(self.process_alive(conv_a_pid))

        self.switch("conv-a")
        self.assertEqual(self.centre_pane_id(), panes.center)
        self.assertEqual(self.pane_pid(panes.center), conv_a_pid)
        self.assertEqual({row[0] for row in self.panes()}, {panes.center})

        self.assertEqual(self.window_option("window-status-format"), "")
        self.assertEqual(self.window_option("window-status-current-format"), tl.STATUS_HINT)
        status_left = self.tmux.run("show-options", "-v", "-t", tl.SESSION_NAME, "status-left")
        self.assertNotIn(tl.STATUS_HINT, status_left)

    def test_centre_pane_shows_only_the_conversation_it_was_switched_to(self) -> None:
        markers = {"conv-a": "MARKER_CONV_A", "conv-b": "MARKER_CONV_B"}

        def centre_command(args: list[str], **_kw) -> str:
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
        bin_path = Path(__file__).resolve().parent.parent / "bin" / "desk-agy"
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

    def test_copy_mode_bindings_and_clipboard_keep_selection_and_pipe_text(self) -> None:
        def centre_command(_args: list[str], **_kw) -> str:
            return "echo COPY_MARKER_12345; sleep 300"

        with mock.patch.object(tl, "pane_shell_command", side_effect=centre_command):
            panes = self.start_with("conv-copy")
        self.wait_for_text(panes.center, "COPY_MARKER_12345")

        self.assertEqual(self.tmux.run("show-options", "-s", "-v", "set-clipboard"), "on")
        expected_copy_cmd = tl.detect_clipboard_command()
        if expected_copy_cmd is not None:
            self.assertEqual(self.tmux.run("show-options", "-s", "-v", "copy-command"), expected_copy_cmd)

        for table in ("copy-mode", "copy-mode-vi"):
            keys = self.tmux.run("list-keys", "-T", table)
            self.assertTrue(
                any("MouseDragEnd1Pane" in line and "copy-pipe-no-clear" in line for line in keys.splitlines()),
                f"{table} missing copy-pipe-no-clear on MouseDragEnd1Pane",
            )

        clip_file = Path(self._tmp.name) / "clipboard.txt"
        self.tmux.run("set-option", "-s", "copy-command", f"cat > {shlex.quote(str(clip_file))}")

        self.tmux.run("copy-mode", "-t", panes.center)
        self.tmux.run("send-keys", "-t", panes.center, "-X", "history-top")
        self.tmux.run("send-keys", "-t", panes.center, "-X", "select-line")
        self.tmux.run("send-keys", "-t", panes.center, "-X", "copy-pipe-no-clear")

        flags = self.tmux.run("display-message", "-p", "-t", panes.center, "#{pane_in_mode} #{selection_present}")
        self.assertEqual(flags, "1 1")

        deadline = time.monotonic() + 2.0
        copied = ""
        while time.monotonic() < deadline:
            if clip_file.exists():
                copied = clip_file.read_text(encoding="utf-8")
                if "COPY_MARKER_12345" in copied:
                    break
            time.sleep(0.05)
        self.assertIn("COPY_MARKER_12345", copied)

        self.tmux.run("send-keys", "-t", panes.center, "-X", "cancel")
        self.assertEqual(self.tmux.run("display-message", "-p", "-t", panes.center, "#{pane_in_mode}"), "0")

    def test_scrollbars_and_touch_scroll_toggle_preserve_pane_widths(self) -> None:
        panes = self.start_with("conv-a")
        self.assertEqual(self.column_widths(), [31, 56, 31])
        self.assertEqual(self.tmux.run("show-options", "-g", "-v", "pane-scrollbars-position"), "right")
        # Auto-hide, its timeout and the theme colours in the slider style arrived in tmux 3.8.
        has_38 = "pane-scrollbars-timeout" in self.tmux.run("show-options", "-g")
        if has_38:
            self.assertEqual(self.tmux.run("show-options", "-g", "-v", "pane-scrollbars"), "auto-hide")
            self.assertEqual(self.tmux.run("show-options", "-g", "-v", "pane-scrollbars-timeout"), tl.SCROLLBAR_TIMEOUT_MS)
            self.assertEqual(
                self.tmux.run("show-options", "-p", "-t", panes.center, "-v", "pane-scrollbars-style"),
                tl.CENTER_SCROLLBAR_STYLE,
            )

        self.switch("conv-b")
        centre_b = self.centre_pane_id()
        self.assertEqual(self.column_widths(), [31, 56, 31])
        if has_38:
            self.assertEqual(
                self.tmux.run("show-options", "-p", "-t", centre_b, "-v", "pane-scrollbars-style"),
                tl.CENTER_SCROLLBAR_STYLE,
            )
        self.assertEqual(self.tmux.run("show-options", "-t", tl.SESSION_NAME, "-v", "@agy_touch_scroll"), "0")

        root_keys = self.tmux.run("list-keys", "-T", "root")
        self.assertIn("MouseDrag1ScrollbarSlider", root_keys)
        self.assertTrue(any("MouseDrag1Pane" in line and "@agy_touch_scroll" in line for line in root_keys.splitlines()))
        for key in ("F6", "M-3"):
            self.assertTrue(any(f" {key} " in line and "@agy_touch_scroll" in line for line in root_keys.splitlines()))

        for table in ("copy-mode", "copy-mode-vi"):
            keys = self.tmux.run("list-keys", "-T", table)
            self.assertTrue(any("MouseDrag1Pane" in line and "scroll-to-mouse" in line
                                and "scroll-to-mouse -e" not in line for line in keys.splitlines()))
            self.assertTrue(any("WheelUpPane" in line and f"-N {tl.WHEEL_SCROLL_LINES}" in line for line in keys.splitlines()))
            self.assertTrue(any("WheelDownPane" in line and f"-N {tl.WHEEL_SCROLL_LINES}" in line for line in keys.splitlines()))

    def test_dragging_visible_scrollbar_slider_does_not_crash_tmux(self) -> None:
        def centre_command(_args: list[str], **_kw) -> str:
            return "seq 1 200; sleep 300"

        with mock.patch.object(tl, "pane_shell_command", side_effect=centre_command):
            panes = self.start_with("conv-sb")
        self.wait_for_text(panes.center, "200")

        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 35, 120, 0, 0))
        env = {**os.environ, "TERM": "xterm-256color"}
        proc = subprocess.Popen(
            ["tmux", "-L", self.socket, "attach-session", "-t", tl.SESSION_NAME],
            stdin=slave, stdout=slave, stderr=slave, env=env,
        )
        os.close(slave)
        try:
            time.sleep(0.4)
            while select.select([master], [], [], 0.05)[0]:
                os.read(master, 8192)
            # Scroll up so the right-edge scrollbar is visible in copy-mode.
            for _ in range(5):
                os.write(master, b"\x1b[<64;60;15M")
                time.sleep(0.05)
            # Drag the 2-column scrollbar slider (cols 87-88) down to bottom and back up.
            for col in (88, 87):
                for seq in (
                    f"\x1b[<0;{col};30M".encode(),
                    f"\x1b[<32;{col};20M".encode(),
                    f"\x1b[<32;{col};35M".encode(),
                    f"\x1b[<32;{col};25M".encode(),
                    f"\x1b[<32;{col};35M".encode(),
                    f"\x1b[<0;{col};35m".encode(),
                ):
                    os.write(master, seq)
                    time.sleep(0.05)
            time.sleep(0.2)
            self.assertTrue(self.tmux.has_session())
            self.assertIsNone(proc.poll())
        finally:
            os.close(master)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)


    def live_pane_ids(self) -> list[str]:
        return self.tmux.run("list-panes", "-s", "-t", tl.SESSION_NAME, "-F", "#{pane_id}").split()

    def test_parked_conversations_past_the_idle_cap_are_reclaimed_but_a_busy_one_is_kept(self) -> None:
        ticks = itertools.count(1000, 10)  # every switch stamps a different second, so the order is known
        panes = self.start_with("conv-a")
        centres = {"conv-a": panes.center}
        live = {"conv-a": LiveSession(RUN_BUSY)}
        names = ("conv-b", "conv-c", "conv-d", "conv-e", "conv-f", "conv-g")
        with mock.patch.object(tl.time, "time", side_effect=lambda: float(next(ticks))), \
                mock.patch.object(self.bridge.provider, "live_states", return_value=live):
            for name in names:
                self.switch(name)
                centres[name] = self.centre_pane_id()
        live_panes = self.live_pane_ids()
        self.assertNotIn(centres["conv-b"], live_panes)  # the longest idle, past the cap of four
        for name in ("conv-a", "conv-c", "conv-d", "conv-e", "conv-f", "conv-g"):
            self.assertIn(centres[name], live_panes)  # the busy one and the rest stay
        self.assertEqual(len(live_panes), 8)  # three on screen plus five parked

    def test_the_age_rule_reclaims_a_parked_conversation_idle_past_the_ttl_on_a_real_server(self) -> None:
        base = float(int(time.time()))
        with mock.patch.object(tl.time, "time", return_value=base):
            panes = self.start_with("conv-a")
            self.switch("conv-b")  # conv-a is parked and stamped at ``base``
            live = {"conv-a": LiveSession(RUN_IDLE, status_since=base - 3600)}
            provider = self.bridge.provider
            with mock.patch.object(provider, "live_states", return_value=live), \
                    mock.patch.object(provider, "reports_status_since", True):
                self.assertEqual(tl.reclaim_hidden(self.tmux, provider, idle_ttl=5, idle_cap=4), [])  # hidden grace
                with mock.patch.object(tl.time, "time", return_value=base + 360):
                    doomed = tl.reclaim_hidden(self.tmux, provider, idle_ttl=5, idle_cap=4)
        self.assertEqual(doomed, [panes.center])
        self.assertNotIn(panes.center, self.live_pane_ids())
        self.assertEqual(self.centre_pane_id(), self.bridge.center_pane)

    def test_a_pinned_parked_conversation_survives_the_age_rule_on_a_real_server_until_unpinned(self) -> None:
        base = float(int(time.time()))
        with mock.patch.object(tl.time, "time", return_value=base):
            panes = self.start_with("conv-a")
            self.switch("conv-b")  # conv-a is parked and stamped at ``base``
            provider = self.bridge.provider
            live = {"conv-a": LiveSession(RUN_IDLE, status_since=base - 3600)}
            with mock.patch.object(provider, "live_states", return_value=live), \
                    mock.patch.object(provider, "reports_status_since", True), \
                    mock.patch.object(tl.time, "time", return_value=base + 360):
                self.assertEqual(pins_mod.flip_pin(pins_mod.pins_path(), provider.name, "conv-a"), (True, None))
                self.assertEqual(pins_mod.load_pins(pins_mod.pins_path()), frozenset({(provider.name, "conv-a")}))
                self.assertEqual(tl.reclaim_hidden(self.tmux, provider, idle_ttl=5, idle_cap=0), [])  # past the TTL, kept
                self.assertIn(panes.center, self.live_pane_ids())
                self.assertEqual(pins_mod.flip_pin(pins_mod.pins_path(), provider.name, "conv-a"), (False, None))
                self.assertEqual(pins_mod.load_pins(pins_mod.pins_path()), frozenset())
                doomed = tl.reclaim_hidden(self.tmux, provider, idle_ttl=5, idle_cap=0)
        self.assertEqual(doomed, [panes.center])

    def test_a_pin_outlives_its_pane_because_it_belongs_to_the_conversation(self) -> None:
        panes = self.start_with("conv-a")
        self.switch("conv-b")  # conv-a is parked in its own window
        provider = self.bridge.provider
        pins_mod.flip_pin(pins_mod.pins_path(), provider.name, "conv-a")
        self.tmux.run("kill-pane", "-t", panes.center)
        self.assertEqual(pins_mod.load_pins(pins_mod.pins_path()), frozenset({(provider.name, "conv-a")}))


if __name__ == "__main__":
    unittest.main()
