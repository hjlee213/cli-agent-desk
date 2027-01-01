"""New sessions for providers that name their own session id (``needs_discovery`` False), plus pane argv and CLI wiring.

A new session gets its id up front (``--session-id``), becomes the active conversation at once, and is resumed
(never given ``--session-id`` again) once its transcript file exists. agy (``needs_discovery`` True) keeps its old flow.
No real tmux server is started: the fake runner from test_provider_names records every argv.
"""

from __future__ import annotations

import io
import os
import runpy
import shlex
import sys
import shutil
import tempfile
import unittest
import uuid
import weakref
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import __main__ as cli  # noqa: E402
from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import providers  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.active_state import read_active_state  # noqa: E402
from cli_agent_desk.data import ALL_WORKSPACES, ConversationSummary  # noqa: E402
from cli_agent_desk.providers.agy import AgyProvider  # noqa: E402
from cli_agent_desk.providers.base import RUN_IDLE, LiveSession, new_session_id  # noqa: E402
from test_provider_names import FAKE_TMUX, CONVS, FakeProvider, Recorder  # noqa: E402  (shared fakes)
from test_tmux import FakeTmux  # noqa: E402
from helpers import conv, skip_state_migration  # noqa: E402

BIN = Path(__file__).resolve().parent.parent / "bin"
FRESH_ID = "11111111-2222-4333-8444-555555555555"

setUpModule = skip_state_migration


class SessionFake(FakeProvider):
    """Claude-like: a new session starts under the id it is given; ``convs`` are the sessions written so far. ``persist``
    also writes the session's transcript file, which is how ``_center_argv`` finds a conversation."""

    needs_discovery = False

    def __init__(self) -> None:
        self.convs: list[ConversationSummary] = []
        self.root = Path(tempfile.mkdtemp(prefix="session-fake-"))
        weakref.finalize(self, shutil.rmtree, str(self.root), True)

    def transcript_path(self, conv_id: str) -> Path | None:
        path = self.root / f"{conv_id}.jsonl"
        return path if path.is_file() else None

    def list_conversations(self, limit: int = 200) -> list[ConversationSummary]:
        return list(self.convs)

    def new_argv(self, session_id: str | None = None) -> list[str]:
        return ["fake-cli", "--session-id", session_id] if session_id else ["fake-cli"]

    def persist(self, conv_id: str) -> None:
        (self.root / f"{conv_id}.jsonl").write_text("{}\n", encoding="utf-8")
        self.convs.append(ConversationSummary(conv_id, "saved", "", 1, None, "/w/one", "", "IDLE", ""))


class DiscoveryFake(FakeProvider):
    """agy-like: the id only appears in the list after launch, so a new session starts with no id."""

    needs_discovery = True


class AbsentSessionRecorder(Recorder):
    """A machine with no workspace yet: ``has-session`` fails, so ``ensure_workspace`` creates one."""

    def runner(self, argv: list[str]):
        if argv[3:4] == ["has-session"]:
            self.calls.append(argv)
            return type("Proc", (), {"returncode": 1, "stdout": "", "stderr": ""})()
        return super().runner(argv)


def words_of(command: str) -> list[str]:
    return shlex.split(command)


def new_window_commands(recorder: Recorder) -> list[str]:
    """The shell command string of every ``new-window`` / ``split-window`` the recorder saw."""
    return [argv[-1] for argv in recorder.calls if argv[3:4] in (["new-window"], ["split-window"])]


class NewSessionIdTests(unittest.TestCase):
    def test_discovery_providers_get_no_id_up_front(self) -> None:
        self.assertIsNone(new_session_id(AgyProvider()))
        self.assertIsNone(new_session_id(DiscoveryFake()))

    def test_session_id_providers_get_a_fresh_uuid_each_time(self) -> None:
        first, second = new_session_id(SessionFake()), new_session_id(SessionFake())
        self.assertEqual(str(uuid.UUID(first)), first)
        self.assertNotEqual(first, second)


class CenterRunnerNewOrResumeTests(unittest.TestCase):
    def _run(self, provider: SessionFake, conv_id: str | None, answers: list[str], runner) -> None:
        replies = iter(answers)
        with redirect_stdout(io.StringIO()):
            tl.run_center_runner(conv_id, "/", runner=runner, read_line=lambda: next(replies), provider=provider)

    def test_unknown_id_starts_a_session_under_that_id(self) -> None:
        calls: list[list[str]] = []
        self._run(SessionFake(), FRESH_ID, [""], lambda argv, **kw: calls.append(argv))
        self.assertEqual(calls, [["fake-cli", "--session-id", FRESH_ID]])

    def test_known_id_resumes_and_never_repeats_the_session_id(self) -> None:
        provider = SessionFake()
        provider.persist(FRESH_ID)
        calls: list[list[str]] = []
        self._run(provider, FRESH_ID, [""], lambda argv, **kw: calls.append(argv))
        self.assertEqual(calls, [["fake-cli", "--resume", FRESH_ID]])

    def test_restart_after_the_session_was_written_resumes_instead_of_reusing_the_id(self) -> None:
        provider = SessionFake()
        calls: list[list[str]] = []

        def runner(argv, **kw):
            calls.append(argv)
            if len(calls) == 1:
                provider.persist(FRESH_ID)  # the CLI writes its session during the first run

        self._run(provider, FRESH_ID, ["\n", ""], runner)  # Enter restarts once, then EOF ends the runner
        self.assertEqual(calls, [["fake-cli", "--session-id", FRESH_ID], ["fake-cli", "--resume", FRESH_ID]])

    def test_restart_before_anything_was_written_keeps_the_same_new_id(self) -> None:
        calls: list[list[str]] = []
        self._run(SessionFake(), FRESH_ID, ["\n", ""], lambda argv, **kw: calls.append(argv))
        self.assertEqual(calls, [["fake-cli", "--session-id", FRESH_ID]] * 2)

    def test_discovery_provider_still_resumes_without_consulting_the_list(self) -> None:
        calls: list[list[str]] = []
        provider = DiscoveryFake()
        with mock.patch.object(provider, "list_conversations", side_effect=AssertionError("not consulted")):
            self._run(provider, "abc", [""], lambda argv, **kw: calls.append(argv))
        self.assertEqual(calls, [["fake-cli", "--resume", "abc"]])


class BridgeAndWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name) / "active.json"
        patch = mock.patch.object(tl, "load_conversations", side_effect=lambda *a, **k: [])
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_new_session_is_the_active_conversation_at_once(self) -> None:
        recorder = Recorder()
        tmux = tl.Tmux(runner=recorder.runner, names=FAKE_TMUX)
        tl.TmuxBridge(tmux, self.state, "%1", provider=SessionFake()).switch(None, "/w/one", [])
        state = read_active_state(self.state)
        self.assertEqual(str(uuid.UUID(state.conversation_id)), state.conversation_id)
        self.assertEqual(state.title, FAKE_TMUX.new_title)
        command = words_of(new_window_commands(recorder)[-1])
        self.assertEqual(command[command.index("--conv") + 1], state.conversation_id)

    def test_a_discovery_provider_new_session_stays_unnamed_until_the_right_pane_finds_it(self) -> None:
        recorder = Recorder()
        tmux = tl.Tmux(runner=recorder.runner, names=FAKE_TMUX)
        tl.TmuxBridge(tmux, self.state, "%1", provider=DiscoveryFake()).switch(None, "/w/one", [])
        self.assertIsNone(read_active_state(self.state).conversation_id)
        self.assertNotIn("--conv", words_of(new_window_commands(recorder)[-1]))

    def test_a_fresh_workspace_for_a_session_provider_starts_under_a_new_id(self) -> None:
        recorder = AbsentSessionRecorder()
        tmux = tl.Tmux(runner=recorder.runner, names=FAKE_TMUX)
        created = tl.ensure_workspace(tmux, 120, 35, 15, self.state, provider=SessionFake())
        state = read_active_state(self.state)
        self.assertTrue(created)
        self.assertEqual(str(uuid.UUID(state.conversation_id)), state.conversation_id)
        centre = [words_of(cmd) for cmd in new_window_commands(recorder) if "--center-runner" in cmd]
        self.assertEqual(centre[0][centre[0].index("--conv") + 1], state.conversation_id)

    def test_a_fresh_workspace_for_agy_keeps_no_id(self) -> None:
        recorder = AbsentSessionRecorder()
        tmux = tl.Tmux(runner=recorder.runner, names=FAKE_TMUX)
        tl.ensure_workspace(tmux, 120, 35, 15, self.state, provider=DiscoveryFake())
        self.assertIsNone(read_active_state(self.state).conversation_id)


class StandaloneNewSessionTests(unittest.TestCase):
    def test_a_new_standalone_session_is_started_under_a_fresh_id_and_a_known_one_is_resumed(self) -> None:
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        provider = SessionFake()
        provider.persist("abcdef12-0000")
        app = app_mod.App(interval=15.0, fd=slave, provider=provider)
        with mock.patch.object(app_mod.subprocess, "run") as run, \
                mock.patch.object(app_mod.App, "_leave_screen"), mock.patch.object(app_mod.App, "_enter_screen"):
            app._activate(None)
            app._activate(provider.convs[0])
        fresh, resumed = (call[0][0] for call in run.call_args_list)
        self.assertEqual(fresh[:2], ["fake-cli", "--session-id"])
        self.assertEqual(str(uuid.UUID(fresh[2])), fresh[2])
        self.assertEqual(resumed, ["fake-cli", "--resume", "abcdef12-0000"])


class PendingAgyFake(DiscoveryFake):
    """agy-like under the name ``agy``: its live states are given, so a test can name the process that holds a conversation."""

    name = "agy"

    def __init__(self, live: dict[str, LiveSession]) -> None:
        self.live = live

    def live_states(self) -> dict[str, LiveSession]:
        return self.live


class PendingAgyPaneTests(unittest.TestCase):
    """8.1a: an agy conversation left before its id is known is taken back by its own process when it is opened later.

    The parked pane has no conversation id (``conv`` is empty), so only its process tree can tell which conversation it runs.
    The panes are a fake table; ``process_children`` is fed the process tree directly.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name) / "active.json"
        patch = mock.patch.object(tl, "load_conversations", side_effect=lambda *a, **k: [])
        patch.start()
        self.addCleanup(patch.stop)
        self.options = {"@fake_center": "%9", "@fake_left": "%0", "@fake_right": "%2", "@fake_win": "@0"}
        self.table = [
            ("%9", "@0", "0", "Y", "100", "agy", "", ""),  # the centre runs Y
            ("%0", "@0", "0", "", "", "", "", ""),
            ("%2", "@0", "0", "", "", "", "", ""),
            ("%1", "@5", "0", "", "50", "agy", "", "900"),  # left before its id was known: runner pid 900
        ]

    def open_x(self, process_table: dict[int, list[int]], live: dict[str, LiveSession]) -> FakeTmux:
        fake = FakeTmux(options=dict(self.options), pane_tables=[self.table])
        bridge = tl.TmuxBridge(tl.Tmux(runner=fake, names=FAKE_TMUX), self.state, "%9", provider=PendingAgyFake(live))
        with mock.patch.object(tl, "process_children", return_value=process_table):
            bridge.switch(conv("X", "/w/one"), "/w/one", [])
        return fake

    def test_opening_a_conversation_left_before_its_id_was_known_reuses_its_pane(self) -> None:
        # the agy under the pending pane (pid 901) holds conversation X's lock
        fake = self.open_x({900: [901]}, {"X": LiveSession(RUN_IDLE, pid=901)})
        self.assertEqual(fake.find("new-window"), [], "a second agy would be started for X")
        self.assertIn(["set-option", "-p", "-t", "%1", "@fake_conv", "X"], fake.commands())

    def test_a_pending_pane_running_some_other_process_is_not_taken_for_x(self) -> None:
        fake = self.open_x({900: [777]}, {"X": LiveSession(RUN_IDLE, pid=901)})
        self.assertEqual(len(fake.find("new-window")), 1)


class PaneArgvTests(unittest.TestCase):
    def test_a_non_default_provider_names_itself_and_its_marker_in_every_pane_command(self) -> None:
        words = words_of(tl.pane_shell_command(["--pane", "right"], provider=FakeProvider()))
        self.assertIn("FAKE_IN_TMUX=1", words)
        self.assertNotIn("CLI_AGENT_DESK_AGY_IN_TMUX=1", words)
        self.assertEqual(words[-2:], ["--provider", "fake"])
        self.assertEqual(words[-4:-2], ["--pane", "right"])

    def test_a_non_default_socket_is_named_only_when_it_differs_from_the_provider_socket(self) -> None:
        own = words_of(tl.pane_shell_command(["--pane", "right"], provider=FakeProvider(), socket=FAKE_TMUX.socket))
        self.assertNotIn("--tmux-socket", own)
        other = words_of(tl.pane_shell_command(["--pane", "right"], provider=FakeProvider(), socket="other"))
        self.assertEqual(other[-4:], ["--provider", "fake", "--tmux-socket", "other"])

    def test_the_default_provider_adds_nothing_to_the_pane_argv(self) -> None:
        words = words_of(tl.pane_shell_command(["--pane", "right"]))
        self.assertEqual(words[-2:], ["--pane", "right"])
        self.assertIn("CLI_AGENT_DESK_AGY_IN_TMUX=1", words)

    def test_toggle_bindings_name_the_provider(self) -> None:
        self.assertTrue(tl.toggle_command("zen", "sock", FakeProvider()).endswith("--tmux-socket sock --provider fake"))
        self.assertTrue(tl.toggle_command("zen", "sock").endswith("--tmux-socket sock"))

    def test_the_workspace_panes_all_carry_the_provider(self) -> None:
        recorder = Recorder()
        tmux = tl.Tmux(runner=recorder.runner, names=FAKE_TMUX)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tl, "load_conversations", return_value=[]):
            tl.create_workspace(tmux, 120, 35, "abc", "/w/one", Path(tmp) / "a.json", 15, provider=FakeProvider())
        pane_cmds = new_window_commands(recorder) + [argv[-1] for argv in recorder.calls if argv[3:4] == ["respawn-pane"]]
        self.assertTrue(pane_cmds)
        for command in pane_cmds:
            self.assertIn("FAKE_IN_TMUX=1", command)
            self.assertTrue(command.endswith("--provider fake"), command)


class CliWiringTests(unittest.TestCase):
    def test_the_centre_runner_and_the_gtk_host_receive_the_selected_provider(self) -> None:
        with mock.patch.dict(providers._FACTORIES, {"fake": FakeProvider}):
            with mock.patch.object(cli, "run_center_runner", return_value=0) as runner:
                cli.main(["--center-runner", "--conv", "abc", "--cwd", "/w/one", "--provider", "fake"])
            from cli_agent_desk import gtk_host as gh

            with mock.patch.object(gh, "launch_gtk_host", return_value=0) as launch:
                cli.main(["--gtk", "--provider", "fake"])
        self.assertEqual(runner.call_args.kwargs["provider"].name, "fake")
        self.assertEqual(launch.call_args.kwargs["provider"].primary.name, "fake")  # the host gets the desk's profile

    def test_the_in_workspace_checks_use_the_provider_marker(self) -> None:
        from cli_agent_desk import gtk_host as gh

        with mock.patch.dict(providers._FACTORIES, {"fake": FakeProvider}), \
                mock.patch.dict(os.environ, {"CLI_AGENT_DESK_AGY_IN_TMUX": "1"}, clear=True), \
                mock.patch.object(gh, "launch_gtk_host", return_value=0) as launch:
            self.assertEqual(cli.main(["--gtk", "--provider", "fake"]), 0)  # agy's marker is not ours
        launch.assert_called_once()
        with mock.patch.dict(providers._FACTORIES, {"fake": FakeProvider}), \
                mock.patch.dict(os.environ, {"FAKE_IN_TMUX": "1"}, clear=True), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(cli.main(["--gtk", "--provider", "fake"]), 1)

    def test_the_claude_wrapper_runs_the_launcher_with_the_claude_provider_first(self) -> None:
        with mock.patch("cli_agent_desk.__main__.main", return_value=0) as main, \
                mock.patch.object(sys, "argv", ["desk-claude", "--interval", "5"]):
            with self.assertRaises(SystemExit) as caught:
                runpy.run_path(str(BIN / "desk-claude"), run_name="__main__")
        main.assert_called_once_with(["--provider", "claude", "--interval", "5"])
        self.assertEqual(caught.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
