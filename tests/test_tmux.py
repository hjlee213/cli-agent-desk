"""Tests for the tmux workspace: command construction (mocked tmux), bridge, centre runner and CLI routing."""

from __future__ import annotations

import io
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_tui import __main__ as cli  # noqa: E402
from agy_tui import tmux_launcher as tl  # noqa: E402
from agy_tui.active_state import read_active_state  # noqa: E402
from agy_tui.data import ConversationSummary  # noqa: E402


class FakeTmux:
    """Records every argv and answers with plausible pane ids for split/new-session."""

    def __init__(self, returncode: int = 0, stderr: str = "", has_session: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.returncode = returncode
        self.stderr = stderr
        self.session_alive = has_session
        self._pane_ids = iter(["%0", "%1", "%2"])

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(argv)
        if argv[3:4] == ["has-session"]:
            return subprocess.CompletedProcess(argv, 0 if self.session_alive else 1, "", "")
        stdout = ""
        if "-P" in argv:
            stdout = next(self._pane_ids) + "\n"
        return subprocess.CompletedProcess(argv, self.returncode, stdout, self.stderr)

    def subcommands(self) -> list[str]:
        return [argv[3] for argv in self.calls]

    def find(self, name: str) -> list[list[str]]:
        return [argv for argv in self.calls if argv[3] == name]


def conv(cid: str, ws: str, title: str = "Title") -> ConversationSummary:
    return ConversationSummary(
        conversation_id=cid,
        title=title,
        preview="",
        step_count=3,
        last_modified_time=datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc),
        workspace_path=ws,
        project_id="",
        status="CASCADE_RUN_STATUS_IDLE",
        parent_conversation_id="",
    )


class WidthTests(unittest.TestCase):
    def test_widths_add_up_to_the_terminal_with_separators(self) -> None:
        for cols in (70, 95, 120, 200):
            with self.subTest(cols=cols):
                left, centre, right = tl.layout_widths(cols)
                self.assertEqual(left + centre + right + 2, cols)
                self.assertGreaterEqual(left, tl.SIDE_MIN)
                self.assertGreaterEqual(right, tl.SIDE_MIN)

    def test_proportions_match_the_brief(self) -> None:
        self.assertEqual(tl.layout_widths(120), (31, 56, 31))
        self.assertEqual(tl.layout_widths(70), (24, 20, 24))

    def test_too_narrow_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            tl.layout_widths(tl.MIN_COLUMNS - 1)
        self.assertEqual(tl.layout_widths(tl.MIN_COLUMNS)[1], tl.CENTER_MIN)


class CommandBuilderTests(unittest.TestCase):
    def test_pane_commands_are_marked_and_point_at_the_bin_wrapper(self) -> None:
        command = tl.pane_shell_command(["--pane", "right"])
        words = shlex.split(command)
        self.assertEqual(words[0], "env")
        self.assertIn(f"{tl.PANE_ENV}=1", words)
        self.assertTrue(words[-3].endswith("agy-tui") or any(w.endswith("bin/agy-tui") for w in words))
        self.assertEqual(words[-2:], ["--pane", "right"])

    def test_sidebar_args_carry_the_centre_pane_id(self) -> None:
        args = tl.sidebar_args(Path("/s/active.json"), "%7", 15)
        self.assertEqual(args[:2], ["--pane", "left"])
        self.assertEqual(args[args.index("--center-pane") + 1], "%7")
        self.assertEqual(args[args.index("--state-file") + 1], "/s/active.json")

    def test_center_command_with_and_without_conversation(self) -> None:
        resumed = shlex.split(tl.center_command("abc", "/w/one"))
        self.assertIn("--center-runner", resumed)
        self.assertEqual(resumed[resumed.index("--conv") + 1], "abc")
        fresh = shlex.split(tl.center_command(None, "/w/one"))
        self.assertNotIn("--conv", fresh)
        self.assertEqual(fresh[fresh.index("--cwd") + 1], "/w/one")

    def test_right_args(self) -> None:
        args = tl.right_args(Path("/s/a.json"), 15)
        self.assertEqual(args, ["--pane", "right", "--state-file", "/s/a.json", "--interval", "15"])


class TmuxWrapperTests(unittest.TestCase):
    def test_every_call_uses_the_private_socket(self) -> None:
        fake = FakeTmux()
        tmux = tl.Tmux(runner=fake)
        tmux.run("list-sessions")
        self.assertEqual(fake.calls[0][:3], ["tmux", "-L", "agy-tui"])

    def test_failures_raise_with_tmux_stderr(self) -> None:
        tmux = tl.Tmux(runner=FakeTmux(returncode=1, stderr="no server running"))
        with self.assertRaises(tl.TmuxError) as ctx:
            tmux.run("split-window")
        self.assertIn("no server running", str(ctx.exception))

    def test_has_session_reports_existence_without_raising(self) -> None:
        self.assertFalse(tl.Tmux(runner=FakeTmux(has_session=False)).has_session())
        self.assertTrue(tl.Tmux(runner=FakeTmux(has_session=True)).has_session())

    def test_attach_argv_and_env_allow_nesting(self) -> None:
        self.assertEqual(tl.attach_argv(), ["tmux", "-L", "agy-tui", "attach-session", "-t", "agy-desktop"])
        env = tl.attach_env({"TMUX": "/tmp/outer,1,0", "HOME": "/h"})
        self.assertNotIn("TMUX", env)
        self.assertEqual(env["HOME"], "/h")


class CreateWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeTmux()
        self.tmux = tl.Tmux(runner=self.fake)
        self.state_path = Path("/tmp/agy-test-state.json")

    def test_session_is_created_with_size_and_options(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, "abc", "/w/one", self.state_path, 15)
        new = self.fake.find("new-session")[0]
        self.assertEqual(new[new.index("-x") + 1], "120")
        self.assertEqual(new[new.index("-y") + 1], "35")
        self.assertEqual(new[new.index("-s") + 1], "agy-desktop")
        flat = [" ".join(argv[3:]) for argv in self.fake.calls]
        self.assertIn("set-option -t agy-desktop mouse on", flat)
        self.assertIn("set-option -t agy-desktop status off", flat)
        self.assertIn("set-option -s focus-events on", flat)
        self.assertIn("set-option -s escape-time 10", flat)

    def test_splits_use_the_brief_widths_and_targets(self) -> None:
        panes = tl.create_workspace(self.tmux, 120, 35, "abc", "/w/one", self.state_path, 15)
        splits = self.fake.find("split-window")
        self.assertEqual(len(splits), 2)
        first, second = splits
        self.assertEqual(first[first.index("-t") + 1], "%0")  # off the sidebar pane
        self.assertEqual(first[first.index("-l") + 1], str(120 - 31 - 1))  # everything right of the sidebar
        self.assertEqual(second[second.index("-t") + 1], "%1")  # the centre pane splits off the monitor
        self.assertEqual(second[second.index("-l") + 1], "31")
        self.assertEqual(panes, tl.WorkspacePanes(left="%0", center="%1", right="%2"))

    def test_centre_runs_agy_and_right_runs_the_monitor(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, "abc", "/w/one", self.state_path, 15)
        first, second = self.fake.find("split-window")
        self.assertIn("--center-runner", first[-1])
        self.assertIn("abc", first[-1])
        self.assertIn("--pane right", second[-1])

    def test_sidebar_is_respawned_with_the_centre_pane_id_and_centre_is_focused(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, None, "/w/one", self.state_path, 15)
        respawn = self.fake.find("respawn-pane")[0]
        self.assertEqual(respawn[respawn.index("-t") + 1], "%0")
        self.assertIn("-k", respawn)
        self.assertIn("--center-pane %1", respawn[-1])
        self.assertIn("--pane left", respawn[-1])
        select = self.fake.find("select-pane")[-1]
        self.assertEqual(select[select.index("-t") + 1], "%1")

    def test_nonexistent_start_directory_falls_back_to_home(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, "abc", "/definitely/missing", self.state_path, 15)
        first = self.fake.find("split-window")[0]
        self.assertEqual(first[first.index("-c") + 1], str(Path.home()))

    def test_tmux_failure_propagates(self) -> None:
        failing = tl.Tmux(runner=FakeTmux(returncode=1, stderr="boom"))
        with self.assertRaises(tl.TmuxError):
            tl.create_workspace(failing, 120, 35, None, "/w", self.state_path, 15)


class EnsureWorkspaceTests(unittest.TestCase):
    def test_existing_session_is_only_attached_to(self) -> None:
        fake = FakeTmux(has_session=True)
        with tempfile.TemporaryDirectory() as tmp:
            created = tl.ensure_workspace(tl.Tmux(runner=fake), 120, 35, 15, Path(tmp) / "a.json")
        self.assertFalse(created)
        self.assertEqual(fake.subcommands(), ["has-session"])

    def test_new_session_records_the_most_recent_conversation_first(self) -> None:
        fake = FakeTmux(has_session=False)
        convs = [conv("newest", "/w/one", "Newest"), conv("older", "/w/two")]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tl, "load_conversations", return_value=convs):
            path = Path(tmp) / "active.json"
            created = tl.ensure_workspace(tl.Tmux(runner=fake), 120, 35, 15, path)
            state = read_active_state(path)
        self.assertTrue(created)
        self.assertEqual(state.conversation_id, "newest")
        self.assertEqual(state.workspace_path, "/w/one")
        self.assertEqual(state.title, "Newest")
        self.assertEqual(state.known_ids, ("newest", "older"))
        self.assertTrue(state.launched_at)
        self.assertIn("new-session", fake.subcommands())

    def test_no_conversations_starts_a_fresh_session_in_home(self) -> None:
        fake = FakeTmux(has_session=False)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tl, "load_conversations", return_value=[]):
            path = Path(tmp) / "active.json"
            tl.ensure_workspace(tl.Tmux(runner=fake), 120, 35, 15, path)
            state = read_active_state(path)
        self.assertIsNone(state.conversation_id)
        self.assertEqual(state.title, tl.NEW_TITLE)
        self.assertEqual(state.workspace_path, str(Path.home()))

    def test_initial_target_helper(self) -> None:
        self.assertEqual(tl.initial_target([])[0], None)
        cid, workspace, title = tl.initial_target([conv("x", "/does/not/exist", "T")])
        self.assertEqual((cid, title), ("x", "T"))
        self.assertEqual(workspace, "/does/not/exist")  # recorded as-is; the tmux cwd falls back to home


class BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "active.json"
        self.fake = FakeTmux()
        self.bridge = tl.TmuxBridge(tl.Tmux(runner=self.fake), self.path, "%1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_switch_writes_state_then_respawns_and_focuses_the_centre(self) -> None:
        item = conv("target", str(Path(self._tmp.name)), "Target chat")
        self.bridge.switch(item, "/ignored", ["target", "other"])
        state = read_active_state(self.path)
        self.assertEqual(state.conversation_id, "target")
        self.assertEqual(state.title, "Target chat")
        self.assertEqual(state.known_ids, ("target", "other"))
        respawn = self.fake.find("respawn-pane")[0]
        self.assertEqual(respawn[3], "respawn-pane")
        self.assertEqual(respawn[respawn.index("-k") + 1:respawn.index("-k") + 3], ["-t", "%1"])
        self.assertEqual(respawn[respawn.index("-c") + 1], str(Path(self._tmp.name)))
        self.assertIn("--conv target", respawn[-1])
        self.assertEqual(self.fake.subcommands()[-1], "select-pane")

    def test_new_session_switch_clears_the_conversation_id(self) -> None:
        self.bridge.switch(None, str(Path(self._tmp.name)), ["a"])
        state = read_active_state(self.path)
        self.assertIsNone(state.conversation_id)
        self.assertEqual(state.title, tl.NEW_TITLE)
        respawn = self.fake.find("respawn-pane")[0]
        self.assertNotIn("--conv", respawn[-1])
        self.assertIn("--center-runner", respawn[-1])

    def test_missing_directory_is_replaced_by_home_for_the_respawn(self) -> None:
        self.bridge.switch(conv("gone", "/no/such/dir"), "/x", [])
        respawn = self.fake.find("respawn-pane")[0]
        self.assertEqual(respawn[respawn.index("-c") + 1], str(Path.home()))


class CenterRunnerTests(unittest.TestCase):
    def test_resumes_the_conversation_and_waits_for_enter_before_restarting(self) -> None:
        calls: list[tuple] = []
        answers = iter(["\n", ""])  # Enter restarts once, then EOF ends the runner

        def runner(argv, cwd, env, check):
            calls.append((argv, cwd, env.get("TERMUX_VERSION")))

        out = io.StringIO()
        with redirect_stdout(out):
            code = tl.run_center_runner("abc", "/", runner=runner, read_line=lambda: next(answers))
        self.assertEqual(code, 0)
        self.assertEqual([c[0] for c in calls], [["agy", "-r", "abc"], ["agy", "-r", "abc"]])
        self.assertEqual(calls[0][2], "1")
        self.assertEqual(out.getvalue().count("[agy exited - select a conversation on the left or press Enter to restart]"), 2)

    def test_new_session_runs_plain_agy(self) -> None:
        calls: list[list[str]] = []
        with redirect_stdout(io.StringIO()):
            tl.run_center_runner(None, "/", runner=lambda argv, **kw: calls.append(argv), read_line=lambda: "")
        self.assertEqual(calls, [["agy"]])

    def test_missing_agy_is_reported_and_the_pane_stays_usable(self) -> None:
        def runner(argv, **kw):
            raise FileNotFoundError("agy")

        out = io.StringIO()
        with redirect_stdout(out):
            code = tl.run_center_runner(None, "/", runner=runner, read_line=lambda: "")
        self.assertEqual(code, 0)
        self.assertIn("agy not found in PATH", out.getvalue())

    def test_ctrl_c_inside_agy_returns_to_the_message(self) -> None:
        def runner(argv, **kw):
            raise KeyboardInterrupt

        out = io.StringIO()
        with redirect_stdout(out):
            tl.run_center_runner("abc", "/", runner=runner, read_line=lambda: "")
        self.assertIn("[agy exited", out.getvalue())


class CliRoutingTests(unittest.TestCase):
    def test_pane_left_requires_a_centre_pane(self) -> None:
        with self.assertRaises(SystemExit) as ctx, redirect_stdout(io.StringIO()):
            cli.main(["--pane", "left"])
        self.assertEqual(ctx.exception.code, 2)

    def test_center_runner_arguments_reach_the_runner(self) -> None:
        with mock.patch.object(cli, "run_center_runner", return_value=0) as runner:
            code = cli.main(["--center-runner", "--conv", "abc", "--cwd", "/w/one"])
        runner.assert_called_once_with("abc", "/w/one")
        self.assertEqual(code, 0)

    def test_default_launch_goes_to_tmux_when_available(self) -> None:
        with mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "launch_tmux_workspace", return_value=True) as launch, \
                mock.patch.object(cli, "App") as app, \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(tl.PANE_ENV, None)
            self.assertEqual(cli.main([]), 0)
        launch.assert_called_once()
        app.assert_not_called()

    def test_standalone_flag_never_touches_tmux(self) -> None:
        with mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "launch_tmux_workspace") as launch, \
                mock.patch.object(cli, "App") as app:
            cli.main(["--standalone"])
        launch.assert_not_called()
        app.assert_called_once()

    def test_inside_a_workspace_pane_the_default_is_standalone(self) -> None:
        with mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "launch_tmux_workspace") as launch, \
                mock.patch.object(cli, "App") as app, \
                mock.patch.dict(os.environ, {tl.PANE_ENV: "1"}):
            cli.main([])
        launch.assert_not_called()
        app.assert_called_once()

    def test_no_tmux_binary_falls_back_to_standalone(self) -> None:
        with mock.patch.object(cli, "tmux_available", return_value=False), \
                mock.patch.object(cli, "launch_tmux_workspace") as launch, \
                mock.patch.object(cli, "App") as app, \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True):
            os.environ.pop(tl.PANE_ENV, None)
            cli.main([])
        launch.assert_not_called()
        app.assert_called_once()

    def test_launch_replaces_the_process_with_tmux_attach(self) -> None:
        execs: list[tuple] = []
        args = cli.build_parser().parse_args(["--interval", "15", "--state-file", "/s/a.json"])
        fake = FakeTmux(has_session=True)
        ok = cli.launch_tmux_workspace(args, tmux=tl.Tmux(runner=fake),
                                       exec_fn=lambda prog, argv, env: execs.append((prog, argv, env)))
        self.assertTrue(ok)
        self.assertEqual(execs[0][1], tl.attach_argv())
        self.assertNotIn("TMUX", execs[0][2])

    def test_broken_tmux_falls_back_with_a_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = cli.build_parser().parse_args(["--state-file", str(Path(tmp) / "a.json")])
            failing = tl.Tmux(runner=FakeTmux(returncode=1, stderr="no tmux"))
            err = io.StringIO()
            with mock.patch.object(cli.sys, "stderr", err), mock.patch.object(tl, "load_conversations", return_value=[]):
                ok = cli.launch_tmux_workspace(args, tmux=failing, exec_fn=lambda *a: self.fail("must not exec"))
        self.assertFalse(ok)
        self.assertIn("starting standalone", err.getvalue())

    def test_pane_once_renders_without_a_terminal(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out), tempfile.TemporaryDirectory() as tmp:
            code = cli.main(["--pane", "right", "--once", "--cols", "28", "--rows", "24",
                             "--state-file", str(Path(tmp) / "none.json")])
        self.assertEqual(code, 0)
        self.assertIn("Waiting for a new", out.getvalue())


if __name__ == "__main__":
    unittest.main()
