"""Runs the real tmux binary on a throwaway socket: ``--restart`` keeps the agent panes, a missing desk pane is made
alone, and Ctrl+C in a desk pane detaches the client while every pane keeps its process.

The agent CLIs are stand-in ``sleep`` processes, so a pane's pid shows whether it survived. The centre of a
desk with a live CLI is one of them, and parked agents are others.
"""

from __future__ import annotations

import fcntl
import os
import pty
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import __main__ as cli  # noqa: E402
from cli_agent_desk import desk as desk_mod  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.providers import get_provider  # noqa: E402
from helpers import conv  # noqa: E402

REPO = str(Path(__file__).resolve().parent.parent)
IN_TMUX_VARS = ("TMUX", "CLI_AGENT_DESK_CLI_IN_TMUX", "CLI_AGENT_DESK_AGY_IN_TMUX", "CLI_AGENT_DESK_CLAUDE_IN_TMUX")


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class DeskRestartTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        (root / "tmux").mkdir()
        # Private tmux dir and XDG dirs: nothing here reaches the user's servers, config, cache or pins.
        patcher = mock.patch.dict(os.environ, {"TMUX_TMPDIR": str(root / "tmux"), "XDG_CONFIG_HOME": str(root / "config"),
                                               "XDG_CACHE_HOME": str(root / "cache")})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in IN_TMUX_VARS:
            os.environ.pop(name, None)
        self.socket = f"desk-restart-test-{os.getpid()}-{id(self) % 100000}"
        self.addCleanup(self._kill_server)  # runs before the cleanups above, while the environment still points here
        self.state_path = root / "active.json"
        self.provider = get_provider("claude")
        self.tmux = tl.Tmux(socket=self.socket, names=self.provider.tmux)
        self.client_fd: int | None = None
        self.client_pid: int | None = None
        self.addCleanup(self._close_client)

    def _kill_server(self) -> None:
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True, check=False)

    # ----- stand-in panes ------------------------------------------------------------------------------------

    def stand_in_panes(self) -> None:
        """Every pane runs ``sleep`` (desk panes and the centre alike): fast, and no sidebar reads a real state."""
        patches = [mock.patch.object(tl, "pane_shell_command", side_effect=lambda args, **kw: "sleep 300")]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def real_desk_panes(self, stand_in_centre: bool) -> None:
        """Desk panes run the real commands (with their environment named in the command); the centre is a stand-in
        ``sleep`` unless ``stand_in_centre`` is False, which keeps the real transcript viewer."""
        real = tl.pane_shell_command
        claude_home = os.path.join(os.environ["XDG_CACHE_HOME"], "claude-home")  # empty: never the user's transcripts
        env = (f"env XDG_CONFIG_HOME={os.environ['XDG_CONFIG_HOME']} XDG_CACHE_HOME={os.environ['XDG_CACHE_HOME']} "
               f"CLAUDE_CONFIG_DIR={claude_home}")
        patches = [mock.patch.object(tl, "pane_shell_command",
                                     side_effect=lambda args, **kw: f"{env} {real(args, **kw)}")]
        if stand_in_centre:
            patches.append(mock.patch.object(tl, "center_command", side_effect=lambda *a, **kw: "sleep 300"))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    # ----- building a desk -----------------------------------------------------------------------------------

    def build(self, *, old_style: bool = False, viewer: bool = False) -> None:
        """A desk of this session: a CLI centre (``viewer`` False) or a transcript viewer centre. ``old_style`` builds it
        the way code before the viewer, the layout option and the desk profile did: columns, no viewer role, no
        layout option."""
        profile = None if old_style else desk_mod.single_desk(self.provider, layout=desk_mod.LAYOUT_BOTTOM)
        conversations = [conv("viewer-conv", "/w/one")] if viewer else []
        with mock.patch.object(tl, "load_conversations", return_value=conversations):
            tl.ensure_workspace(self.tmux, 150, 40, 1.0, self.state_path, provider=self.provider, idle_ttl=5.0,
                                idle_cap=4, profile=profile, provider_given=False)

    def park_agent(self, conv_id: str) -> str:
        """A parked agent pane in its own window, stamped like a conversation pane (``""`` is a conversation not known yet)."""
        pane = self.tmux.run("new-window", "-d", "-t", self.tmux.names.session, "-n", "agent", "-P", "-F", "#{pane_id}",
                             "sleep 300")
        self.tmux.run("set-option", "-p", "-t", pane, self.tmux.names.opt("conv"), conv_id)
        self.tmux.run("set-option", "-p", "-t", pane, self.tmux.names.opt("provider"), self.provider.name)
        self.tmux.run("set-option", "-p", "-t", pane, self.tmux.names.opt("last_used"), str(int(time.time())))
        return pane

    # ----- reading the session -------------------------------------------------------------------------------

    def pane_pids(self) -> dict[str, str]:
        """Live pane id -> pid of the pane's process, for every pane of the session."""
        out = self.tmux.run("list-panes", "-s", "-t", self.tmux.names.session, "-F", "#{pane_id} #{pane_pid} #{pane_dead}")
        return {pane: pid for pane, pid, dead in (line.split() for line in out.splitlines()) if dead == "0"}

    def agent_pids(self) -> dict[str, str]:
        return {pane.pane_id: self.pane_pids()[pane.pane_id] for pane in tl.running_agent_panes(self.tmux)}

    def server_pid(self) -> str:
        """Pid of the tmux server: it changes only when the server was stopped and started again."""
        return self.tmux.run("display-message", "-p", "-t", self.tmux.names.session, "#{pid}")

    def meta(self) -> tl.WorkspaceMeta:
        return tl.read_workspace_meta(self.tmux)

    def has_session(self) -> bool:
        return self.tmux.has_session()

    # ----- running the launcher ------------------------------------------------------------------------------

    def run_main(self, *argv: str, conversations: list | None = None) -> int:
        """Run desk-claude's ``main`` on this socket: the launch attaches, so the exec is replaced by a no-op."""
        real_launch = cli.launch_tmux_workspace

        def launch(args, profile=None):
            return real_launch(args, profile=profile, exec_fn=lambda *a: None)

        with mock.patch.object(cli, "_stdin_is_tty", return_value=True), \
                mock.patch.object(cli, "migrate_legacy_state", return_value=[]), \
                mock.patch.object(cli, "launch_tmux_workspace", side_effect=launch), \
                mock.patch.object(tl, "load_conversations", return_value=conversations or []), \
                redirect_stdout(StringIO()):
            return cli.main([*argv, "--provider", "claude", "--tmux-socket", self.socket])

    def restart(self, conversations: list | None = None) -> int:
        return self.run_main("--restart", conversations=conversations)

    # ----- the pty client ------------------------------------------------------------------------------------

    def attach_client(self, session: str | None = None) -> None:
        """Attach a tmux client through a pty, the way the desk's terminal does. Its output is read by ``pump``."""
        self._close_client()
        pid, fd = pty.fork()
        if pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 150, 0, 0))
            os.execvp("tmux", ["tmux", "-L", self.socket, "attach-session", "-t", session or self.tmux.names.session])
        self.client_pid, self.client_fd = pid, fd
        self.assertTrue(self.wait_until(lambda: self.clients() == 1), "the client did not attach")

    def _close_client(self) -> None:
        if self.client_pid is not None:
            try:
                os.kill(self.client_pid, signal.SIGKILL)
                os.waitpid(self.client_pid, 0)
            except (ProcessLookupError, ChildProcessError):
                pass
        if self.client_fd is not None:
            os.close(self.client_fd)
        self.client_pid = self.client_fd = None

    def clients(self) -> int:
        proc = subprocess.run(["tmux", "-L", self.socket, "list-clients", "-F", "#{client_name}"],
                              capture_output=True, text=True, check=False)
        return len(proc.stdout.split()) if proc.returncode == 0 else 0

    def pump(self, seconds: float) -> None:
        """Let tmux run for ``seconds`` while the client's output is read, so the client never blocks on a full pty."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.client_fd is None:
                time.sleep(0.05)
                continue
            ready, _, _ = select.select([self.client_fd], [], [], 0.05)
            if ready:
                try:
                    os.read(self.client_fd, 65536)
                except OSError:  # the client has gone: its pty is closed
                    os.close(self.client_fd)
                    self.client_fd = None

    def wait_until(self, condition, timeout: float = 10.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if condition():
                return True
            self.pump(0.1)
        return condition()

    def client_exited(self) -> bool:
        if self.client_pid is None:
            return True
        done, _status = os.waitpid(self.client_pid, os.WNOHANG)
        return done == self.client_pid

    def ctrl_c(self, pane_id: str) -> None:
        """Focus ``pane_id`` and press Ctrl+C on the attached client, as a user at the desk would."""
        self.tmux.run("select-pane", "-t", pane_id)
        os.write(self.client_fd, b"\x03")

    # ----- restart: agent panes survive ----------------------------------------------------------------------

    def test_restart_keeps_every_agent_pane_and_rebuilds_the_desk_panes(self) -> None:
        self.stand_in_panes()
        self.build()
        self.park_agent("parked-a")
        self.park_agent("")  # a brand-new conversation whose id is not known yet
        agents = self.agent_pids()
        server = self.server_pid()
        old_desk = {self.meta().left, self.meta().right}
        self.assertEqual(len(agents), 3)

        self.assertEqual(self.restart(), 0)

        self.assertEqual(self.server_pid(), server, "the tmux server was restarted")
        self.assertEqual(self.agent_pids(), agents, "an agent pane was restarted or moved")
        meta = self.meta()
        self.assertEqual(meta.layout, desk_mod.LAYOUT_BOTTOM)
        self.assertTrue({meta.left, meta.right}.isdisjoint(old_desk), "the desk panes were not rebuilt")
        self.assertIn(meta.left, self.pane_pids())
        self.assertIn(meta.right, self.pane_pids())
        self.assertIn("F2", self.tmux.run("list-keys", "-T", "root"))  # bindings applied again
        self.assertIn(" F1 ", self.tmux.run("list-keys", "-T", "root"))  # and the F1 help popup

    def test_restart_upgrades_an_old_style_workspace_without_losing_its_sessions(self) -> None:
        self.stand_in_panes()
        self.build(old_style=True)
        self.park_agent("parked-a")
        agents = self.agent_pids()
        server = self.server_pid()
        before = self.meta()
        self.assertEqual(before.layout, desk_mod.LAYOUT_COLUMNS)  # the old workspace has no layout option

        self.assertEqual(self.restart(), 0)

        self.assertEqual(self.server_pid(), server)
        self.assertEqual(self.agent_pids(), agents)
        after = self.meta()
        self.assertEqual(after.layout, desk_mod.LAYOUT_BOTTOM)
        self.assertEqual(self.tmux.run("show-options", "-v", "-t", self.tmux.names.session, self.tmux.names.opt("layout")),
                         desk_mod.LAYOUT_BOTTOM)
        self.assertNotIn(after.left, (before.left, before.right))

    def test_restart_with_a_viewer_centre_rebuilds_the_viewer_and_keeps_the_parked_agents(self) -> None:
        self.stand_in_panes()
        self.build(viewer=True)
        centre = self.meta().center
        self.park_agent("parked-a")
        agents = self.agent_pids()

        self.assertEqual(self.restart([conv("viewer-conv", "/w/one")]), 0)

        self.assertEqual(self.agent_pids(), agents)
        meta = self.meta()
        self.assertNotEqual(meta.center, centre, "the viewer was kept, but a restart rebuilds it")
        self.assertEqual(self.tmux.run("show-options", "-p", "-v", "-t", meta.center, self.tmux.names.opt("role")), "viewer")
        self.assertEqual(len(self.tmux.run("list-panes", "-t", meta.window, "-F", "#{pane_id}").splitlines()), 3)

    def test_restart_without_an_agent_pane_starts_the_session_fresh(self) -> None:
        self.stand_in_panes()
        self.build(viewer=True)  # a viewer centre runs no agent: only the desk's own panes
        server = self.server_pid()

        self.assertEqual(self.restart([conv("viewer-conv", "/w/one")]), 0)

        self.assertTrue(self.has_session())
        self.assertNotEqual(self.server_pid(), server)

    # ----- a launch on a running session recreates only what is missing --------------------------------------

    def test_a_missing_side_pane_is_recreated_alone(self) -> None:
        self.stand_in_panes()
        self.build()
        self.park_agent("parked-a")
        agents = self.agent_pids()
        for side in ("left", "right"):
            before = self.pane_pids()
            meta = self.meta()
            self.tmux.run("kill-pane", "-t", meta.pane(side))
            self.assertTrue(tl.ensure_workspace(self.tmux, 150, 40, 1.0, self.state_path, provider=self.provider,
                                                idle_ttl=5.0, idle_cap=4, profile=desk_mod.single_desk(self.provider)))
            after = self.pane_pids()
            self.assertEqual(self.agent_pids(), agents)
            self.assertEqual(sum(1 for pane in after if pane not in before), 1, f"more than {side} was made")
            self.assertIn(self.meta().pane(side), after)

    def test_a_missing_viewer_centre_is_restored_beside_the_live_sides(self) -> None:
        self.stand_in_panes()
        self.build(viewer=True)
        self.park_agent("parked-a")
        agents = self.agent_pids()
        sides = [self.meta().left, self.meta().right]
        self.tmux.run("kill-pane", "-t", self.meta().center)

        self.assertTrue(tl.ensure_workspace(self.tmux, 150, 40, 1.0, self.state_path, provider=self.provider,
                                            idle_ttl=5.0, idle_cap=4, profile=desk_mod.single_desk(self.provider)))

        self.assertEqual(self.agent_pids(), agents)
        self.assertEqual([self.meta().left, self.meta().right], sides)
        self.assertEqual(self.tmux.run("show-options", "-p", "-v", "-t", self.meta().center, self.tmux.names.opt("role")),
                         "viewer")

    def test_a_dead_side_pane_is_recreated_and_the_agents_are_untouched(self) -> None:
        self.stand_in_panes()
        self.build()
        self.park_agent("parked-a")
        agents = self.agent_pids()
        self.tmux.run("set-option", "-w", "-t", self.tmux.names.session, "remain-on-exit", "on")
        left = self.meta().left
        pid = self.pane_pids()[left]
        os.kill(int(pid), signal.SIGKILL)  # the sidebar's process dies; with remain-on-exit its pane stays, dead
        self.assertTrue(self.wait_until(lambda: self.tmux.run("display-message", "-p", "-t", left, "#{pane_dead}") == "1"))

        self.assertTrue(tl.ensure_workspace(self.tmux, 150, 40, 1.0, self.state_path, provider=self.provider,
                                            idle_ttl=5.0, idle_cap=4, profile=desk_mod.single_desk(self.provider)))

        self.assertEqual(self.agent_pids(), agents)
        self.assertNotEqual(self.meta().left, left)
        self.assertIn(self.meta().left, self.pane_pids())

    def test_restart_from_a_viewer_desk_shows_the_new_desk_not_a_parked_agent(self) -> None:
        self.stand_in_panes()
        self.build(viewer=True)
        agent = self.park_agent("parked-a")
        self.tmux.run("select-window", "-t", agent)

        self.assertEqual(self.restart(), 0)

        current = self.tmux.run("display-message", "-p", "-t", self.tmux.names.session, "#{window_id}")
        self.assertEqual(current, self.meta().window)
        self.assertIn(agent, self.pane_pids())

    def test_restart_refuses_a_main_window_with_two_centres_before_killing_anything(self) -> None:
        self.stand_in_panes()
        self.build()
        self.tmux.run("split-window", "-t", self.meta().center, "sleep 300")  # a second non-desk pane in the main window
        before = self.pane_pids()
        server = self.server_pid()

        self.assertEqual(self.restart(), 1)

        self.assertEqual(self.pane_pids(), before)
        self.assertEqual(self.server_pid(), server)

    def test_kill_stops_the_agents_as_well(self) -> None:
        self.stand_in_panes()
        self.build()
        agent = self.park_agent("parked-a")
        self.assertIn(agent, self.pane_pids())

        with redirect_stdout(StringIO()):
            self.assertEqual(cli.main(["--kill", "--provider", "claude", "--tmux-socket", self.socket]), 0)

        self.assertFalse(self.has_session())

    # ----- Ctrl+C detaches the client and touches no pane ----------------------------------------------------

    def ctrl_c_detaches(self, pane_id: str) -> None:
        # A drawn screen means the process has its signal handler and has flushed early input; on a loaded phone that
        # takes far longer than a fixed pause.
        self.assertTrue(self.wait_until(lambda: self.tmux.run("capture-pane", "-p", "-t", pane_id).strip() != "",
                                        timeout=60.0), "the pane never drew its screen")
        pids = self.pane_pids()
        server = self.server_pid()
        self.attach_client()
        self.ctrl_c(pane_id)
        self.assertTrue(self.wait_until(lambda: self.clients() == 0), "Ctrl+C did not detach the client")
        self.assertTrue(self.wait_until(self.client_exited), "the attached process did not end")
        self.assertEqual(self.pane_pids(), pids, "a pane was touched by Ctrl+C")
        self.assertEqual(self.server_pid(), server)
        self.attach_client()  # the desk is still there to attach to again
        self.assertEqual(self.pane_pids(), pids)

    def test_ctrl_c_in_the_sidebar_detaches_and_keeps_the_pane(self) -> None:
        self.real_desk_panes(stand_in_centre=True)
        self.build()
        self.ctrl_c_detaches(self.meta().left)

    def test_ctrl_c_in_the_context_pane_detaches_and_keeps_the_pane(self) -> None:
        self.real_desk_panes(stand_in_centre=True)
        self.build()
        self.ctrl_c_detaches(self.meta().right)

    def test_ctrl_c_in_the_transcript_viewer_detaches_and_keeps_the_pane(self) -> None:
        self.real_desk_panes(stand_in_centre=False)
        self.build(viewer=True)
        self.ctrl_c_detaches(self.meta().center)

    def test_ctrl_c_at_the_enter_prompt_detaches_and_the_runner_keeps_waiting(self) -> None:
        # A centre runner whose CLI has exited: the stand-in CLI returns at once, so the Enter prompt is shown.
        script = (f"import os, sys; sys.path.insert(0, {REPO!r}); from cli_agent_desk import tmux_launcher as tl; "
                  f"tl.run_center_runner(None, '/', runner=lambda argv, cwd, env, check: None, "
                  f"detach=lambda: tl.detach_pane_client(tl.Tmux(socket={self.socket!r}), os.environ['TMUX_PANE']))")
        self.tmux.run("new-session", "-d", "-s", "prompt", "-x", "120", "-y", "30", shlex.join([sys.executable, "-c", script]))
        pane = self.tmux.run("list-panes", "-t", "prompt", "-F", "#{pane_id}")
        self.attach_client("prompt")
        self.assertTrue(self.wait_until(lambda: "press Enter" in self.tmux.run("capture-pane", "-p", "-t", pane)))
        pid = self.tmux.run("display-message", "-p", "-t", pane, "#{pane_pid}")

        self.ctrl_c(pane)

        self.assertTrue(self.wait_until(lambda: self.clients() == 0), "Ctrl+C did not detach the client")
        self.assertEqual(self.tmux.run("display-message", "-p", "-t", pane, "#{pane_pid}"), pid,
                         "the runner did not survive Ctrl+C at its prompt")
        self.assertIn("press Enter", self.tmux.run("capture-pane", "-p", "-t", pane))
        self.attach_client("prompt")
        os.write(self.client_fd, b"\x04")  # end of input: the runner returns and its pane, the last one, closes
        self.assertTrue(self.wait_until(lambda: not self.tmux.has_session("prompt")), "the runner did not end on EOF")


if __name__ == "__main__":
    unittest.main()
