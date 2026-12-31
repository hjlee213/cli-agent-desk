"""Idle reclaim of parked conversations: the pure policy, the child-process guard, the CLI options and their threading.

Tmux is faked with ``FakeTmux`` from ``test_tmux``; process tables are fed in directly or read from a
fake ``/proc`` tree in a temporary directory, so no test depends on the processes that happen to run.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import __main__ as cli  # noqa: E402
from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import pins as pins_mod  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.providers import agy as agy_mod  # noqa: E402
from cli_agent_desk.providers import get_provider  # noqa: E402
from cli_agent_desk.providers.base import RUN_BACKGROUND, RUN_BUSY, RUN_IDLE, RUN_WAITING, LiveSession  # noqa: E402
from test_tmux import WORKSPACE_OPTIONS, FakeTmux, pane_row  # noqa: E402
from helpers import skip_state_migration  # noqa: E402

NOW = 10_000.0
NOW_INT = int(NOW)

setUpModule = skip_state_migration


def idle(pane_id: str, hidden: float, since: float | None = None, kids: bool = False) -> tl.HiddenPane:
    return tl.HiddenPane(pane_id, RUN_IDLE, hidden, since, kids)


class ReclaimPolicyTests(unittest.TestCase):
    def test_a_long_idle_pane_that_was_just_hidden_is_not_reclaimed(self) -> None:
        panes = [idle("%1", hidden=NOW - 10, since=NOW - 3600)]
        self.assertEqual(tl.reclaim(panes, NOW, ttl=300, idle_cap=4), [])

    def test_the_age_rule_is_timed_from_the_later_of_idle_start_and_hidden_time(self) -> None:
        self.assertEqual(tl.reclaim([idle("%1", NOW - 400, NOW - 3600)], NOW, ttl=300, idle_cap=4), ["%1"])
        self.assertEqual(tl.reclaim([idle("%1", NOW - 200, NOW - 3600)], NOW, ttl=300, idle_cap=4), [])

    def test_without_a_status_time_the_hidden_time_alone_counts(self) -> None:
        self.assertEqual(tl.reclaim([idle("%1", NOW - 400)], NOW, ttl=300, idle_cap=4), ["%1"])
        self.assertEqual(tl.reclaim([idle("%2", NOW - 100)], NOW, ttl=300, idle_cap=4), [])

    def test_ttl_zero_turns_the_age_rule_off(self) -> None:
        self.assertEqual(tl.reclaim([idle("%1", 0.0, 0.0)], NOW, ttl=0, idle_cap=4), [])

    def test_ttl_zero_still_enforces_the_cap(self) -> None:
        panes = [idle(f"%{i}", float(i)) for i in range(6)]  # %0 hidden longest
        self.assertEqual(tl.reclaim(panes, NOW, ttl=0, idle_cap=4), ["%0", "%1"])

    def test_cap_overflow_goes_longest_idle_first(self) -> None:
        since = {"%1": 50, "%2": 10, "%3": 40, "%4": 20, "%5": 60, "%6": 30}
        panes = [idle(pane, NOW - 1000, NOW - 100 + value) for pane, value in since.items()]
        self.assertEqual(tl.reclaim(panes, NOW, ttl=300, idle_cap=4), ["%2", "%4"])

    def test_cap_overflow_spares_a_long_idle_pane_that_was_just_hidden(self) -> None:
        panes = [idle("%1", NOW - 2, NOW - 3600)] + [idle(f"%{n}", NOW - 10 * n, NOW - 10 * n) for n in range(2, 6)]
        self.assertEqual(tl.reclaim(panes, NOW, ttl=300, idle_cap=4), ["%5"])

    def test_a_pane_without_a_status_time_is_ordered_by_its_hidden_time(self) -> None:
        panes = [idle("%1", NOW - 50), idle("%2", NOW - 60, since=NOW - 5)]
        self.assertEqual(tl.reclaim(panes, NOW, ttl=300, idle_cap=1), ["%1"])

    def test_busy_and_waiting_panes_are_neither_reclaimed_nor_counted(self) -> None:
        busy_and_waiting = [tl.HiddenPane("%1", RUN_BUSY, 0.0, 0.0), tl.HiddenPane("%2", RUN_WAITING, 0.0, 0.0)]
        four = [idle(f"%{10 + i}", NOW - 5) for i in range(4)]
        self.assertEqual(tl.reclaim(busy_and_waiting + four, NOW, ttl=300, idle_cap=4), [])
        fifth = idle("%20", NOW - 1)
        self.assertEqual(tl.reclaim(busy_and_waiting + four + [fifth], NOW, ttl=300, idle_cap=4), ["%10"])

    def test_a_pane_with_children_is_neither_reclaimed_nor_counted(self) -> None:
        guarded = idle("%1", 0.0, 0.0, kids=True)  # long past the TTL, but a background job is running
        four = [idle(f"%{10 + i}", NOW - 5) for i in range(4)]
        self.assertEqual(tl.reclaim([guarded] + four, NOW, ttl=300, idle_cap=4), [])
        self.assertEqual(tl.reclaim([guarded] + four + [idle("%14", NOW - 1)], NOW, ttl=300, idle_cap=4), ["%10"])

    def test_the_age_rule_runs_before_the_cap_so_the_remaining_count_decides(self) -> None:
        expired = idle("%1", 0.0, 0.0)
        four = [idle(f"%{10 + i}", NOW - 5) for i in range(4)]
        self.assertEqual(tl.reclaim([expired] + four, NOW, ttl=300, idle_cap=4), ["%1"])

    def test_idle_cap_zero_reclaims_every_idle_pane(self) -> None:
        panes = [idle("%1", NOW - 1), idle("%2", NOW - 1), tl.HiddenPane("%3", RUN_BUSY, 0.0, 0.0)]
        self.assertEqual(tl.reclaim(panes, NOW, ttl=0, idle_cap=0), ["%1", "%2"])

    def test_nothing_parked_means_nothing_to_reclaim(self) -> None:
        self.assertEqual(tl.reclaim([], NOW, ttl=300, idle_cap=4), [])


PROC_TREE = {
    "1": "init",  # parent 0
    "100": "claude",  # parent 1
    "200": "my app (beta)",  # parent 1, command with spaces and parentheses
    "101": "zsh -c (x) y",  # parent 100
    "102": "sleep",  # parent 101: two levels below claude
}
PROC_PARENTS = {"1": 0, "100": 1, "200": 1, "101": 100, "102": 101}


def write_stat(proc: Path, pid: str, ppid: int, comm: str) -> None:
    (proc / pid).mkdir()
    (proc / pid / "stat").write_text(f"{pid} ({comm}) S {ppid} {pid} {pid} 0 -1 4194560\n", encoding="utf-8")


class ProcessTableTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.proc = self.base / "proc"
        self.proc.mkdir()
        for pid, comm in PROC_TREE.items():
            write_stat(self.proc, pid, PROC_PARENTS[pid], comm)
        (self.proc / "self").mkdir()  # not a process: ignored
        (self.proc / "300").mkdir()  # exited during the scan: no stat file

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_the_fake_proc_tree_maps_each_parent_to_its_children(self) -> None:
        table = tl.read_proc_table(self.proc)
        self.assertEqual({k: sorted(v) for k, v in table.items()}, {0: [1], 1: [100, 200], 100: [101], 101: [102]})

    def test_a_malformed_stat_line_makes_the_proc_reader_fail(self) -> None:
        (self.proc / "400").mkdir()
        (self.proc / "400" / "stat").write_text("400 (broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            tl.read_proc_table(self.proc)

    def test_an_unreadable_proc_falls_back_to_ps(self) -> None:
        table = tl.process_children(self.base / "missing", ps_output=lambda: "100 1\n101 100\n")
        self.assertEqual(table, {1: [100], 100: [101]})

    def test_ps_output_is_read_line_by_line(self) -> None:
        self.assertEqual(tl.read_ps_table(lambda: "  100     1\n\n  101   100\n"), {1: [100], 100: [101]})

    def test_no_readable_process_table_is_none(self) -> None:
        def ps_fails() -> str:
            raise OSError("ps is missing")

        self.assertIsNone(tl.process_children(self.base / "missing", ps_output=ps_fails))
        self.assertIsNone(tl.process_children(self.base / "missing", ps_output=lambda: "not a table\n"))

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "needs /proc")
    def test_the_real_proc_lists_a_child_of_this_process(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            table = tl.process_children()
            self.assertIsNotNone(table)
            self.assertIn(child.pid, table.get(os.getpid(), []))
        finally:
            child.kill()
            child.wait()


class _VanishingRunner(FakeTmux):
    """A FakeTmux whose kill-pane fails for the panes named, as it does for a pane that is already gone."""

    def __init__(self, *args, vanished: tuple[str, ...] = (), **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.vanished = set(vanished)

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        if argv[3:4] == ["kill-pane"] and argv[-1] in self.vanished:
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", "can't find pane")
        return super().__call__(argv)


class StubProvider:
    """Only the members ``reclaim_hidden`` reads: a name, the live states and whether they carry status times."""

    name = "stub"

    def __init__(self, live: dict[str, LiveSession] | None = None, status_times: bool = True) -> None:
        self.live = live or {}
        self.reports_status_since = status_times
        self.asked = 0

    def live_states(self) -> dict[str, LiveSession]:
        self.asked += 1
        return self.live


def layout(background: list[tuple[str, ...]]) -> list[tuple[str, ...]]:
    """Left %0, centre %1 (conversation ``cur``) and right %2 in the main window, plus the parked panes."""
    return [pane_row("%0", "@0"), pane_row("%1", "@0", conv_id="cur", last_used="100"), pane_row("%2", "@0"), *background]


def parked(index: int, conv_id: str, last_used: int) -> tuple[str, ...]:
    return pane_row(f"%{10 + index}", "@5", conv_id=conv_id, last_used=str(last_used))


def parked_with_pid(index: int, conv_id: str, last_used: int, pid: int) -> tuple[str, ...]:
    """A parked pane row that also names its pane process (``#{pane_pid}``, the last column)."""
    return (f"%{10 + index}", "@5", "0", conv_id, str(last_used), "", "", str(pid))


def isolated_pins(testcase: unittest.TestCase) -> Path:
    """A pins file in a temporary directory, so no test reads or writes the user's real pins.json."""
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    return Path(tmp.name) / "pins.json"


class ReclaimHiddenTests(unittest.TestCase):
    def setUp(self) -> None:
        clock = mock.patch.object(tl.time, "time", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.pins_file = isolated_pins(self)

    def run_sweep(self, table: list[tuple[str, ...]], provider: StubProvider | None = None, *, idle_ttl: float = 5.0,
                  idle_cap: int = 4, children=None, vanished: tuple[str, ...] = ()) -> tuple[list[str], _VanishingRunner]:
        fake = _VanishingRunner(options=dict(WORKSPACE_OPTIONS), pane_tables=[table], vanished=vanished)
        doomed = tl.reclaim_hidden(tl.Tmux(runner=fake), provider or StubProvider(), idle_ttl, idle_cap, children=children,
                                   pins_file=self.pins_file)
        return doomed, fake

    def test_an_idle_parked_conversation_past_the_ttl_is_reclaimed_and_a_recent_one_is_kept(self) -> None:
        table = layout([parked(0, "old", NOW_INT - 3600), parked(1, "fresh", NOW_INT - 10)])
        live = {"old": LiveSession(RUN_IDLE, status_since=NOW - 3600), "fresh": LiveSession(RUN_IDLE, status_since=NOW - 10)}
        doomed, fake = self.run_sweep(table, StubProvider(live))
        self.assertEqual(doomed, ["%10"])
        self.assertEqual([c for c in fake.commands() if c[0] == "kill-pane"], [["kill-pane", "-t", "%10"]])

    def test_idle_ttl_is_given_in_minutes(self) -> None:
        table = layout([parked(0, "stale", NOW_INT - 60), parked(1, "recent", NOW_INT - 20)])
        doomed, _ = self.run_sweep(table, StubProvider(), idle_ttl=0.5)  # 30 seconds
        self.assertEqual(doomed, ["%10"])

    def test_the_cap_applies_to_parked_conversations_without_a_live_marker(self) -> None:
        table = layout([parked(i, f"c{i}", NOW_INT - 10 - i) for i in range(5)])
        doomed, _ = self.run_sweep(table, StubProvider())
        self.assertEqual(doomed, ["%14"])  # five idle, cap four: the one hidden longest goes

    def test_without_status_times_the_age_rule_stays_off_but_the_cap_applies(self) -> None:
        table = layout([parked(0, "old", NOW_INT - 3600)])
        doomed, _ = self.run_sweep(table, StubProvider(status_times=False))
        self.assertEqual(doomed, [])
        table = layout([parked(i, f"c{i}", NOW_INT - 10 - i) for i in range(5)])
        doomed, _ = self.run_sweep(table, StubProvider(status_times=False))
        self.assertEqual(doomed, ["%14"])

    def test_busy_and_waiting_parked_conversations_are_never_reclaimed(self) -> None:
        table = layout([parked(0, "busy", NOW_INT - 3600), parked(1, "waiting", NOW_INT - 3600)])
        live = {"busy": LiveSession(RUN_BUSY, status_since=NOW - 3600),
                "waiting": LiveSession(RUN_WAITING, "input needed", NOW - 3600)}
        doomed, _ = self.run_sweep(table, StubProvider(live), idle_cap=0)
        self.assertEqual(doomed, [])

    def test_a_parked_agent_with_a_child_process_is_protected(self) -> None:
        table = layout([parked(0, "kid", NOW_INT - 3600)])
        live = {"kid": LiveSession(RUN_IDLE, status_since=NOW - 3600, pid=4242)}
        doomed, _ = self.run_sweep(table, StubProvider(live), children=lambda: {4242: [9001]})
        self.assertEqual(doomed, [])

    def test_a_two_level_descendant_protects_its_ancestor(self) -> None:
        table = layout([parked(0, "deep", NOW_INT - 3600)])
        live = {"deep": LiveSession(RUN_IDLE, status_since=NOW - 3600, pid=4242)}
        doomed, _ = self.run_sweep(table, StubProvider(live), children=lambda: {4242: [4243], 4243: [4244]})
        self.assertEqual(doomed, [])

    def test_a_grandchild_in_a_fake_proc_tree_protects_its_claude_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            for pid, ppid in ((100, 1), (101, 100), (102, 101)):  # claude, its shell, the sleep under the shell
                write_stat(proc, str(pid), ppid, "x")
            table = layout([parked(0, "deep", NOW_INT - 3600)])
            live = {"deep": LiveSession(RUN_IDLE, status_since=NOW - 3600, pid=100)}
            doomed, _ = self.run_sweep(table, StubProvider(live), children=lambda: tl.read_proc_table(proc))
        self.assertEqual(doomed, [])

    def test_an_unreadable_process_table_protects_every_live_agent(self) -> None:
        table = layout([parked(0, "kid", NOW_INT - 3600), parked(1, "bare", NOW_INT - 3600)])
        live = {"kid": LiveSession(RUN_IDLE, status_since=NOW - 3600, pid=4242),
                "bare": LiveSession(RUN_IDLE, status_since=NOW - 3600)}
        doomed, _ = self.run_sweep(table, StubProvider(live), children=lambda: None)
        self.assertEqual(doomed, ["%11"])

    def test_a_conversation_without_a_live_marker_is_reclaimed_on_its_hidden_time(self) -> None:
        table = layout([parked(0, "gone", NOW_INT - 3600)])
        doomed, _ = self.run_sweep(table, StubProvider())
        self.assertEqual(doomed, ["%10"])

    def test_a_parked_pane_without_live_state_is_kept_while_a_job_runs_under_its_agent(self) -> None:
        # 8.1b: no live marker, so only the pane's own tree can say it is working: runner 500 -> agent 501 -> job 502
        table = layout([parked_with_pid(0, "gone", NOW_INT - 3600, 500)])
        doomed, _ = self.run_sweep(table, StubProvider(), idle_cap=0, children=lambda: {500: [501], 501: [502]})
        self.assertEqual(doomed, [])

    def test_a_parked_pane_whose_agent_has_no_children_is_reclaimed_so_the_agent_does_not_pin_it(self) -> None:
        table = layout([parked_with_pid(0, "gone", NOW_INT - 3600, 500)])
        doomed, _ = self.run_sweep(table, StubProvider(), idle_cap=0, children=lambda: {500: [501]})
        self.assertEqual(doomed, ["%10"])

    def test_an_unreadable_process_table_keeps_a_parked_pane_without_live_state(self) -> None:
        table = layout([parked_with_pid(0, "gone", NOW_INT - 3600, 500)])
        doomed, _ = self.run_sweep(table, StubProvider(), idle_cap=0, children=lambda: None)
        self.assertEqual(doomed, [])

    def test_the_centre_and_side_panes_are_never_candidates(self) -> None:
        table = [pane_row("%0", "@5", last_used="1"), pane_row("%1", "@0", conv_id="cur", last_used="1"),
                 pane_row("%2", "@5", last_used="1")]
        live = {"cur": LiveSession(RUN_IDLE, status_since=0.0)}
        doomed, _ = self.run_sweep(table, StubProvider(live))
        self.assertEqual(doomed, [])

    def test_a_pane_without_a_stamp_is_still_being_set_up_and_is_left_alone(self) -> None:
        table = [*layout([]), pane_row("%10", "@5"), pane_row("%11", "@6", conv_id="new")]
        doomed, fake = self.run_sweep(table, StubProvider({"new": LiveSession(RUN_IDLE, status_since=0.0)}))
        self.assertEqual(doomed, [])
        self.assertEqual([c for c in fake.commands() if c[0] == "kill-pane"], [])

    def test_a_pane_that_vanished_meanwhile_is_skipped_quietly(self) -> None:
        table = layout([parked(0, "gone", NOW_INT - 3600)])
        doomed, fake = self.run_sweep(table, StubProvider(), vanished=("%10",))
        self.assertEqual(doomed, ["%10"])
        self.assertIn(["kill-pane", "-t", "%10"], fake.commands())

    def test_nothing_is_read_when_nothing_is_parked(self) -> None:
        provider = StubProvider()
        children = mock.Mock(return_value={})
        doomed, _ = self.run_sweep(layout([]), provider, children=children)
        self.assertEqual(doomed, [])
        self.assertEqual(provider.asked, 0)
        children.assert_not_called()

    def test_the_process_table_is_read_only_when_an_idle_parked_agent_has_a_process(self) -> None:
        children = mock.Mock(return_value={})
        live = {"bare": LiveSession(RUN_IDLE, status_since=NOW - 10)}  # a marker without a pid
        doomed, _ = self.run_sweep(layout([parked(0, "bare", NOW_INT - 10)]), StubProvider(live), children=children)
        self.assertEqual(doomed, [])
        children.assert_not_called()


class IdleOptionTests(unittest.TestCase):
    def test_defaults_are_unset_so_the_saved_setting_or_five_minutes_and_four_idle_applies(self) -> None:
        args = cli.build_parser().parse_args([])
        self.assertEqual((args.idle_ttl, args.idle_cap), (None, None))

    def test_values_are_parsed(self) -> None:
        args = cli.build_parser().parse_args(["--idle-ttl", "1.5", "--idle-cap", "2"])
        self.assertEqual((args.idle_ttl, args.idle_cap), (1.5, 2))

    def test_zero_ttl_is_accepted_and_negative_or_non_finite_values_are_refused(self) -> None:
        for argv in (["--idle-cap", "-1"], ["--idle-ttl", "-1"], ["--idle-ttl", "nan"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                cli.main(argv)
            self.assertEqual(caught.exception.code, 2)
        self.assertEqual(cli.build_parser().parse_args(["--idle-ttl", "0"]).idle_ttl, 0.0)

    def test_right_args_carry_the_idle_options_before_the_layout_file(self) -> None:
        args = tl.right_args(Path("/s/a.json"), 15, Path("/s/l.json"), 2.5, 3)
        self.assertEqual(args, ["--pane", "right", "--state-file", "/s/a.json", "--interval", "15",
                                "--idle-ttl", "2.5", "--idle-cap", "3", "--layout-file", "/s/l.json"])

    def test_sidebar_args_carry_the_idle_cap_only_when_given(self) -> None:
        with_cap = tl.sidebar_args(Path("/s/a.json"), "%7", 15, idle_cap=3)
        self.assertEqual(with_cap[-2:], ["--idle-cap", "3"])
        self.assertNotIn("--idle-cap", tl.sidebar_args(Path("/s/a.json"), "%7", 15))

    def test_the_workspace_hands_the_idle_options_to_the_right_and_left_panes(self) -> None:
        fake = FakeTmux(has_session=False)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tl, "load_conversations", return_value=[]):
            tl.ensure_workspace(tl.Tmux(runner=fake), 120, 35, 15, Path(tmp) / "a.json", idle_ttl=2.5, idle_cap=3)
        right = [argv[-1] for argv in fake.calls if "--pane right" in argv[-1]]
        left = [argv[-1] for argv in fake.calls if "--pane left" in argv[-1]]
        self.assertEqual(len(right), 1)
        self.assertIn("--idle-ttl 2.5 --idle-cap 3", right[0])
        self.assertEqual(len(left), 1)
        self.assertIn("--idle-cap 3", left[0])

    def test_gtk_forwards_non_default_idle_options(self) -> None:
        from cli_agent_desk import gtk_host as gh

        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(gh, "launch_gtk_host", return_value=0) as launch:
            cli.main(["--gtk", "--idle-ttl", "2", "--idle-cap", "3"])
        self.assertEqual(launch.call_args.kwargs["app_args"], ["--idle-ttl", "2", "--idle-cap", "3"])


class RightPaneSweepTests(unittest.TestCase):
    def setUp(self) -> None:
        fd = os.open(os.devnull, os.O_RDWR)
        self.addCleanup(os.close, fd)
        self.fd = fd

    def test_the_right_pane_sweeps_on_refresh_only_when_the_launcher_asks(self) -> None:
        tmux = tl.Tmux(runner=FakeTmux())
        with mock.patch.object(app_mod, "reload_state"), mock.patch.object(app_mod, "reclaim_hidden") as sweep:
            off = app_mod.App(interval=15.0, fd=self.fd, mode="right", tmux=tmux)
            off.refresh_data()
            sweep.assert_not_called()
            on = app_mod.App(interval=15.0, fd=self.fd, mode="right", tmux=tmux, reclaim=True, idle_ttl=2.0, idle_cap=3)
            on.refresh_data()
        sweep.assert_called_once()
        self.assertIs(sweep.call_args.args[0], tmux)
        self.assertEqual(sweep.call_args.args[2:], (2.0, 3))

    def test_the_standalone_pane_never_sweeps(self) -> None:
        with mock.patch.object(app_mod, "reload_state"), mock.patch.object(app_mod, "reclaim_hidden") as sweep:
            app = app_mod.App(interval=15.0, fd=self.fd, mode="standalone", reclaim=True)
            app.refresh_data()
        sweep.assert_not_called()


class ProviderLiveStateTests(unittest.TestCase):
    def test_claude_and_agy_both_report_status_times(self) -> None:
        self.assertTrue(get_provider("claude").reports_status_since)
        self.assertTrue(get_provider("agy").reports_status_since)

    def test_agy_maps_running_and_open_conversations_to_busy_and_idle_with_their_times(self) -> None:
        provider = get_provider("agy")
        last = datetime.fromtimestamp(NOW, tz=timezone.utc)
        listed = [
            mock.Mock(conversation_id="run", is_running=True, last_modified_time=last),
            mock.Mock(conversation_id="open", is_running=False, last_modified_time=last),
            mock.Mock(conversation_id="closed", is_running=False, last_modified_time=last),
        ]
        with mock.patch.object(provider, "list_conversations", return_value=listed), \
                mock.patch.object(agy_mod, "live_lock_ids", return_value=frozenset({"open"})), \
                mock.patch.object(agy_mod, "presence_pids", return_value={"open": 4242}):
            self.assertEqual(provider.live_states(), {
                "run": LiveSession(RUN_BUSY, status_since=NOW),
                "open": LiveSession(RUN_IDLE, status_since=NOW, pid=4242),
            })


class PinAndBackgroundReclaimTests(unittest.TestCase):
    """A background shell and a pin both keep a parked pane out of the sweep, and neither counts towards the cap."""

    def setUp(self) -> None:
        clock = mock.patch.object(tl.time, "time", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.pins_file = isolated_pins(self)

    def sweep(self, tables: list[list[tuple[str, ...]]], live: dict[str, LiveSession], idle_cap: int = 4) -> tuple[list[str], list[list[str]]]:
        fake = _VanishingRunner(options=dict(WORKSPACE_OPTIONS), pane_tables=tables)
        doomed = tl.reclaim_hidden(tl.Tmux(runner=fake), StubProvider(live), 5.0, idle_cap, children=lambda: {},
                                   pins_file=self.pins_file)
        return doomed, [c for c in fake.commands() if c[0] == "kill-pane"]

    def test_a_background_pane_is_neither_reclaimed_nor_counted(self) -> None:
        background = tl.HiddenPane("%1", RUN_BACKGROUND, 0.0, 0.0)  # long hidden and idle, but a shell is running
        four = [idle(f"%{10 + i}", NOW - 5) for i in range(4)]
        self.assertEqual(tl.reclaim([background] + four, NOW, ttl=300, idle_cap=4), [])
        self.assertEqual(tl.reclaim([background] + four + [idle("%20", NOW - 1)], NOW, ttl=300, idle_cap=4), ["%10"])

    def test_a_pinned_pane_is_never_reclaimed_by_age_or_cap_and_is_not_counted(self) -> None:
        pinned = tl.HiddenPane("%1", RUN_IDLE, 0.0, 0.0, pinned=True)
        self.assertEqual(tl.reclaim([pinned], NOW, ttl=300, idle_cap=0), [])
        four = [idle(f"%{10 + i}", NOW - 5) for i in range(4)]
        self.assertEqual(tl.reclaim([pinned] + four, NOW, ttl=300, idle_cap=4), [])
        self.assertEqual(tl.reclaim([pinned] + four + [idle("%20", NOW - 1)], NOW, ttl=300, idle_cap=4), ["%10"])

    def test_a_background_shell_parked_conversation_is_kept_by_the_sweep(self) -> None:
        table = layout([parked(0, "shell", NOW_INT - 3600)])
        live = {"shell": LiveSession(RUN_BACKGROUND, status_since=NOW - 3600, pid=4242)}
        doomed, kills = self.sweep([table], live, idle_cap=0)
        self.assertEqual(doomed, [])
        self.assertEqual(kills, [])

    def test_a_pinned_parked_conversation_is_kept_and_not_counted_against_the_cap(self) -> None:
        pins_mod.flip_pin(self.pins_file, "stub", "kept")
        table = layout([parked(0, "kept", NOW_INT - 3600), parked(1, "c1", NOW_INT - 10), parked(2, "c2", NOW_INT - 11)])
        live = {"kept": LiveSession(RUN_IDLE, status_since=NOW - 3600)}
        doomed, kills = self.sweep([table], live, idle_cap=2)
        self.assertEqual(doomed, [])  # past the TTL but pinned; the two others fit under a cap of two
        self.assertEqual(kills, [])

    def test_a_pin_is_per_provider_so_the_same_id_of_another_provider_is_reclaimed(self) -> None:
        pins_mod.flip_pin(self.pins_file, "agy", "old")
        table = layout([parked(0, "old", NOW_INT - 3600)])
        live = {"old": LiveSession(RUN_IDLE, status_since=NOW - 3600)}
        doomed, _ = self.sweep([table], live)
        self.assertEqual(doomed, ["%10"])

    def test_a_pin_added_during_the_scan_stops_the_kill(self) -> None:
        # The listing reads no pins; the re-read just before the kill reads the pin made in the meantime.
        table = layout([parked(0, "old", NOW_INT - 3600)])
        live = {"old": LiveSession(RUN_IDLE, status_since=NOW - 3600)}
        with mock.patch.object(tl, "load_pins", side_effect=[frozenset(), frozenset({("stub", "old")})]) as read:
            doomed, kills = self.sweep([table], live)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(doomed, [])
        self.assertEqual(kills, [])


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class ParkedProcessTreeRealTmuxTests(unittest.TestCase):
    """8.1b on a real tmux server: two parked panes without live state. Each runs ``sh`` (the runner) and its child is the
    stand-in agent. A has an agent without children; B's agent runs a job. Only A may be reclaimed, at cap zero."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": tmp.name, "XDG_CONFIG_HOME": tmp.name, "XDG_CACHE_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TMUX", None)
        self.tmux = tl.Tmux(socket=f"desk-reclaim-test-{os.getpid()}")
        self.addCleanup(subprocess.run, ["tmux", "-L", self.tmux.socket, "kill-server"], capture_output=True, check=False)
        self.pins_file = Path(tmp.name) / "pins.json"
        self.tmux.run("new-session", "-d", "-s", tl.SESSION_NAME, "-n", "main", "sleep 900")
        main = self.tmux.run("display-message", "-p", "-t", f"{tl.SESSION_NAME}:main", "#{pane_id}")
        win = self.tmux.run("display-message", "-p", "-t", f"{tl.SESSION_NAME}:main", "#{window_id}")
        for name in ("center", "left", "right"):
            self.tmux.run("set-option", "-t", tl.SESSION_NAME, self.tmux.names.opt(name), main)
        self.tmux.run("set-option", "-t", tl.SESSION_NAME, self.tmux.names.opt("win"), win)

    def park(self, name: str, command: str, conv_id: str) -> str:
        pane = self.tmux.run("new-window", "-d", "-t", tl.SESSION_NAME, "-n", name, "-P", "-F", "#{pane_id}", command)
        self.tmux.run("set-option", "-p", "-t", pane, self.tmux.names.opt("conv"), conv_id)
        self.tmux.run("set-option", "-p", "-t", pane, self.tmux.names.opt("last_used"), str(int(time.time()) - 3600))
        return pane

    def pane_pid(self, pane: str) -> int:
        return int(self.tmux.run("display-message", "-p", "-t", pane, "#{pane_pid}"))

    def wait_for_children(self, pid: int, timeout: float = 10.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline and not tl.read_proc_table().get(pid):
            time.sleep(0.05)
        self.assertTrue(tl.read_proc_table().get(pid), f"no child process under pane pid {pid}")

    def test_only_the_parked_pane_whose_agent_has_no_job_is_reclaimed(self) -> None:
        bare = self.park("bare", "sh -c 'sleep 900; :'", "gone1")  # runner sh -> agent (sleep) with no children
        busy = self.park("busy", "sh -c 'sh -c \"sleep 900; :\"; :'", "gone2")  # runner -> agent sh -> job sleep
        self.wait_for_children(self.pane_pid(bare))
        self.wait_for_children(self.pane_pid(busy))
        agent = tl.read_proc_table()[self.pane_pid(busy)][0]
        self.wait_for_children(agent)
        doomed = tl.reclaim_hidden(self.tmux, StubProvider(), idle_ttl=5.0, idle_cap=0, pins_file=self.pins_file)
        self.assertEqual(doomed, [bare])
        alive = self.tmux.run("list-panes", "-s", "-t", tl.SESSION_NAME, "-F", "#{pane_id}").split()
        self.assertIn(busy, alive)
        self.assertNotIn(bare, alive)


if __name__ == "__main__":
    unittest.main()
