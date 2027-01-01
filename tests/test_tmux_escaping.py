"""Paths and names that tmux would format-expand (``#(...)``, ``#{...}``, ``##``, ``$NAME``) reach the panes literally, and
no command in them runs. Runs the real tmux binary on a throwaway socket, with stub commands instead of the desk's pane
commands. A ``#(touch PWNED)`` would create ``PWNED`` in the tmux server's working directory, which is a temporary
directory of each test, so the marker is looked for there.
"""

from __future__ import annotations

import itertools
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.providers import get_provider  # noqa: E402
from helpers import skip_state_migration  # noqa: E402

setUpModule = skip_state_migration

HOSTILE = ("x#(touch PWNED)", "a##b", "a#{pane_id}b", "a$HOMEb")  # folder names: a command, a doubled hash, a format, a variable
MARKER = "PWNED"
_counter = itertools.count()


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class FormatExpansionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name)  # the tmux server's working directory: a ``#(touch ...)`` writes here
        self.folders = self.work / "folders"
        self.folders.mkdir()
        self.state_path = self.work / "active.json"
        self._env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": str(self.work / "tmux"), "SHELL": "/bin/sh",
                                                 "HOME": str(self.work), "XDG_CONFIG_HOME": str(self.work / "config")})
        self._env.start()
        self.addCleanup(self._env.stop)
        for stub in (mock.patch.object(tl, "pane_shell_command", side_effect=lambda args, **kw: "sleep 300"),
                     mock.patch.object(tl, "load_conversations", return_value=[])):
            stub.start()
            self.addCleanup(stub.stop)
        self.servers: list[str] = []
        self.addCleanup(self._kill_servers)

    def _kill_servers(self) -> None:
        for socket in self.servers:
            subprocess.run(["tmux", "-L", socket, "kill-server"], capture_output=True, check=False)

    def new_server(self) -> tl.Tmux:
        """A tmux handle on a fresh private socket. Commands run in the temporary directory, so the server starts there."""
        socket = f"desk-agy-esc-{os.getpid()}-{next(_counter)}"
        self.servers.append(socket)
        work = str(self.work)
        return tl.Tmux(socket=socket, runner=lambda argv: subprocess.run(
            argv, cwd=work, capture_output=True, text=True, check=False))

    def folder(self, name: str) -> str:
        path = self.folders / name
        path.mkdir(exist_ok=True)
        return str(path)

    def wait_for(self, read, expected: str) -> str:
        """Poll ``read()`` until it gives ``expected`` (tmux reports a new pane's path a moment late)."""
        value = ""
        for _ in range(50):
            value = read()
            if value == expected:
                break
            time.sleep(0.1)
        return value

    def pane_path(self, tmux: tl.Tmux, pane: str) -> str:
        return tmux.run("display-message", "-p", "-t", pane, "#{pane_current_path}")

    def marker_written(self) -> bool:
        """Whether a command ran: its marker file is in the working directory. It is removed, so each check stands alone."""
        time.sleep(0.5)  # a ``#(...)`` job runs at once; the pause only lets a slow one land
        found = (self.work / MARKER).exists()
        (self.work / MARKER).unlink(missing_ok=True)
        return found

    def test_the_workspace_and_its_shell_panel_open_at_the_literal_folder(self) -> None:
        for name in HOSTILE:
            with self.subTest(folder=name):
                (self.work / MARKER).unlink(missing_ok=True)  # a marker left by an earlier, failed case is not this case's
                tmux = self.new_server()
                folder = self.folder(name)
                panes = tl.create_workspace(tmux, 120, 35, None, folder, self.state_path, 15)
                expected = os.path.realpath(folder)
                self.assertEqual(self.wait_for(lambda: self.pane_path(tmux, panes.center), expected), expected)
                shell = tl.show_tool(tmux, folder)
                self.assertEqual(self.wait_for(lambda: self.pane_path(tmux, shell), expected), expected)
                self.assertFalse(self.marker_written())

    def test_a_background_conversation_window_opens_at_the_literal_folder(self) -> None:
        tmux = self.new_server()
        provider = get_provider()
        panes = tl.create_workspace(tmux, 120, 35, None, str(self.work), self.state_path, 15)
        folder = self.folder(HOSTILE[0])
        bridge = tl.TmuxBridge(tmux, self.state_path, panes.center, provider=provider)
        pane = bridge._start_background_pane("x#(touch PWNED)", folder, "1", provider)
        expected = os.path.realpath(folder)
        self.assertEqual(self.wait_for(lambda: self.pane_path(tmux, pane), expected), expected)
        names = tmux.run("list-windows", "-t", tmux.names.session, "-F", "#{window_name}").splitlines()
        self.assertIn("conv-x#(touch", names)  # the name is literal: the hash and the command are not expanded
        self.assertFalse(self.marker_written())

    def test_the_shell_panel_command_line_reaches_the_runner_literally(self) -> None:
        # run-shell expands formats, so the binding's command is escaped; the stub records each argument it was given.
        record = self.work / "argv.txt"
        stub = ["/bin/sh", "-c", f'printf "%s\\n" "$@" > {shlex.quote(str(record))}', "sh"]
        for name in HOSTILE:
            with self.subTest(folder=name):
                record.unlink(missing_ok=True)
                state = self.folders / name / "a.json"
                tmux = self.new_server()
                tmux.run("new-session", "-d", "-s", "probe", "sleep 300")
                with mock.patch.object(tl, "self_command", return_value=stub):
                    line = tl.tool_command_line(["--tool-panel", "toggle"], "sock#{pane_id}", state_path=state)
                    tmux.run("run-shell", line)
                args = record.read_text(encoding="utf-8").splitlines()
                self.assertEqual(args[args.index("--state-file") + 1], str(state))
                self.assertEqual(args[args.index("--tmux-socket") + 1], "sock#{pane_id}")
                self.assertFalse(self.marker_written())

    def test_the_pane_exited_hook_passes_the_literal_state_path(self) -> None:
        # The hook is parsed twice (if-shell, then run-shell), so a quote, a dollar and a hash each survive both levels.
        record = self.work / "hook-argv.txt"
        stub = ["/bin/sh", "-c", f'printf "%s\\n" "$@" > {shlex.quote(str(record))}', "sh"]
        for name in HOSTILE:
            with self.subTest(folder=name):
                record.unlink(missing_ok=True)
                state = self.folders / name / "active.json"
                tmux = self.new_server()
                with mock.patch.object(tl, "self_command", return_value=stub):
                    tl.create_workspace(tmux, 120, 35, None, str(self.work), self.state_path, 15)
                    tl._bind_toggles(tmux, None, None, state_path=state)
                    # A short-lived shell pane that exits on its own fires pane-exited (kill-pane does not); the hook's
                    # condition is the panel's own pane, recorded in the session option the desk uses.
                    pane = tmux.run("new-window", "-d", "-t", tmux.names.session, "-P", "-F", "#{pane_id}", "sleep 1")
                    tmux.run("set-option", "-t", tmux.names.session, tmux.names.opt("tool_pane"), pane)
                    deadline = time.time() + 10
                    while not record.exists() and time.time() < deadline:
                        time.sleep(0.1)
                self.assertTrue(record.exists(), "the pane-exited hook did not run the sync command")
                args = record.read_text(encoding="utf-8").splitlines()
                self.assertEqual(args[args.index("--state-file") + 1], str(state))
                self.assertFalse(self.marker_written())

    def test_a_positional_command_is_not_format_expanded(self) -> None:
        # The desk's pane commands are positional, and tmux does not expand them: a doubled hash would reach the shell.
        out = self.work / "literal.txt"
        tmux = self.new_server()
        tmux.run("new-session", "-d", "-s", "probe", "-c", str(self.work),
                 f"sh -c {shlex.quote(f'printf %s x#{{pane_id}}y > {out}; sleep 300')}")
        self.assertEqual(self.wait_for(lambda: out.read_text() if out.exists() else "", "x#{pane_id}y"), "x#{pane_id}y")


if __name__ == "__main__":
    unittest.main()
