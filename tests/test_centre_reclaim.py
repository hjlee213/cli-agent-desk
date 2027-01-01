"""Idle reclaim of the centre pane (a grey conversation in the centre), the input-box reading it relies on, the client
input stamp, and Auto exit. Tmux is faked with ``FakeTmux``; the clock is patched as in test_reclaim. No test touches a
real tmux server, a real CLI, or the user's pins file.
"""

from __future__ import annotations

import os
import pty
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import pins as pins_mod  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.input_box import input_box_empty  # noqa: E402
from cli_agent_desk.providers.base import RUN_BACKGROUND, RUN_BUSY, RUN_IDLE, RUN_WAITING, LiveSession  # noqa: E402
from test_reclaim import NOW, NOW_INT, StubProvider, isolated_pins  # noqa: E402
from test_tmux import WORKSPACE_OPTIONS, FakeTmux, pane_row  # noqa: E402
from helpers import skip_state_migration  # noqa: E402

setUpModule = skip_state_migration

RULE = "─" * 40
EMPTY_BOX = f"{RULE}\n\x1b[1m>\x1b[22m \x1b[2mTry \"fix the lint errors\"\x1b[22m\n{RULE}\n  ? for shortcuts\n"
TYPED_BOX = f"{RULE}\n> fix the lint erm\n{RULE}\n  ? for shortcuts\n"
WAITING_SCREEN = "Do you want to run this command?\n  1. Yes\n  2. No\n"


class InputBoxTests(unittest.TestCase):
    def test_a_box_with_only_dim_placeholder_text_is_empty(self) -> None:
        self.assertTrue(input_box_empty(EMPTY_BOX, "claude"))

    def test_a_box_with_a_bare_prompt_is_empty(self) -> None:
        self.assertTrue(input_box_empty(f"{RULE}\n>\n{RULE}\n", "claude"))

    def test_typed_text_that_is_not_dim_is_a_draft(self) -> None:
        self.assertFalse(input_box_empty(TYPED_BOX, "claude"))

    def test_a_draft_typed_after_a_placeholder_is_a_draft(self) -> None:
        screen = f"{RULE}\n> \x1b[2mTry\x1b[22m hello\n{RULE}\n"
        self.assertFalse(input_box_empty(screen, "claude"))

    def test_a_second_line_of_text_is_a_draft(self) -> None:
        screen = f"{RULE}\n>\n  and a second line\n{RULE}\n"
        self.assertFalse(input_box_empty(screen, "claude"))

    def test_a_boxed_input_with_frame_glyphs_is_read_the_same_way(self) -> None:
        self.assertFalse(input_box_empty(f"│ > \x1b[2mTry\x1b[22m             │\n{RULE}\n", "claude"))  # no top rule
        boxed = f"╭{RULE}╮\n│ > \x1b[2mTry\x1b[22m │\n╰{RULE}╯\n"
        self.assertTrue(input_box_empty(boxed, "claude"))

    def test_a_screen_without_two_rules_is_unknown(self) -> None:
        self.assertFalse(input_box_empty(WAITING_SCREEN, "claude"))
        self.assertFalse(input_box_empty(f"{RULE}\n> \n", "claude"))

    def test_a_region_without_a_prompt_is_unknown(self) -> None:
        self.assertFalse(input_box_empty(f"{RULE}\nplain text\n{RULE}\n", "claude"))

    def test_an_empty_or_too_long_region_is_unknown(self) -> None:
        self.assertFalse(input_box_empty(f"{RULE}\n{RULE}\n", "claude"))
        long_body = "\n".join(["> "] + ["x"] * 20)
        self.assertFalse(input_box_empty(f"{RULE}\n{long_body}\n{RULE}\n", "claude"))

    def test_the_other_cli_is_never_read_as_empty(self) -> None:
        self.assertFalse(input_box_empty(EMPTY_BOX, "agy"))
        self.assertFalse(input_box_empty(EMPTY_BOX, ""))

    def test_an_empty_capture_is_unknown(self) -> None:
        self.assertFalse(input_box_empty("", "claude"))


class ScreenRunner(FakeTmux):
    """A FakeTmux that answers ``capture-pane`` with ``screen`` and ``list-clients`` with ``clients``."""

    def __init__(self, *args, screen: str = "", clients: str = "", **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.screen = screen
        self.clients = clients

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        if argv[3:4] == ["capture-pane"]:
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, self.screen, "")
        if argv[3:4] == ["list-clients"]:
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, self.clients, "")
        return super().__call__(argv)


def centre_row(conv: str = "cur", last_used: int = 100, provider: str = "", dead: str = "0", role: str = "",
               pid: int = 0) -> tuple[str, ...]:
    """The centre pane row of ``list-panes -s`` (the full eight fields, as ``_session_panes`` reads them). ``last_used`` is
    epoch seconds; a float would be read as 0 by ``_session_panes``, which wants digits."""
    return ("%1", "@0", dead, conv, str(int(last_used)), provider, role, str(pid))


def table(centre: tuple[str, ...]) -> list[tuple[str, ...]]:
    """Left %0, the centre (``centre``) and right %2, all in the main window."""
    return [pane_row("%0", "@0"), centre, pane_row("%2", "@0")]


def idle_live(since: float, pid: int | None = None) -> dict[str, LiveSession]:
    return {"cur": LiveSession(RUN_IDLE, status_since=since, pid=pid)}


class CentreReclaimTests(unittest.TestCase):
    def setUp(self) -> None:
        clock = mock.patch.object(tl.time, "time", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.pins_file = isolated_pins(self)

    def provider(self, live: dict[str, LiveSession] | None = None, name: str = "claude") -> StubProvider:
        stub = StubProvider(idle_live(NOW - 600) if live is None else live)
        stub.name = name
        return stub

    def run_centre(self, rows, provider: StubProvider | None = None, *, screen: str = EMPTY_BOX, idle_ttl: float = 5.0,
                   options: dict[str, str] | None = None, clients: str = "", children=None,
                   tables: list | None = None) -> tuple[bool, ScreenRunner]:
        opts = dict(WORKSPACE_OPTIONS)
        opts["@agy_input"] = str(int(NOW - 1000))  # the desk last saw input long ago unless a test says otherwise
        opts.update(options or {})
        fake = ScreenRunner(options=opts, pane_tables=tables or [rows], screen=screen, clients=clients)
        done = tl.reclaim_centre_pane(tl.Tmux(runner=fake), provider or self.provider(), idle_ttl,
                                      pins_file=self.pins_file, children=children)
        return done, fake

    def killed(self, fake: ScreenRunner) -> list[list[str]]:
        return [argv for argv in fake.calls if argv[3:4] == ["kill-pane"]]

    def test_an_idle_centre_past_the_ttl_with_an_empty_box_is_reclaimed(self) -> None:
        done, fake = self.run_centre(table(centre_row(last_used=100)), provider=self.provider(idle_live(NOW - 600)))
        self.assertTrue(done)
        self.assertEqual([argv[-1] for argv in self.killed(fake)], ["%1"])

    def test_the_age_is_timed_from_the_later_of_the_status_change_and_the_time_in_view(self) -> None:
        recent_view = centre_row(last_used=NOW_INT - 60)
        self.assertFalse(self.run_centre(table(recent_view), provider=self.provider(idle_live(NOW - 600)))[0])
        recent_status = centre_row(last_used=NOW_INT - 600)
        self.assertFalse(self.run_centre(table(recent_status), provider=self.provider(idle_live(NOW - 60)))[0])

    def test_a_provider_without_status_times_never_has_its_centre_reclaimed(self) -> None:
        stub = self.provider(idle_live(NOW - 3600))
        stub.reports_status_since = False
        self.assertFalse(self.run_centre(table(centre_row(last_used=NOW_INT - 3600)), stub)[0])

    def test_a_centre_one_minute_short_of_the_ttl_is_kept(self) -> None:
        # Only the age rule can doom the centre, so one minute short of the TTL it stays.
        done, fake = self.run_centre(table(centre_row(last_used=NOW_INT - 240)), self.provider(idle_live(NOW - 240)))
        self.assertFalse(done)
        self.assertEqual(self.killed(fake), [])

    def test_ttl_zero_turns_the_centre_reclaim_off(self) -> None:
        self.assertFalse(self.run_centre(table(centre_row()), idle_ttl=0)[0])

    def test_busy_waiting_and_background_centres_are_kept(self) -> None:
        for status in (RUN_BUSY, RUN_WAITING, RUN_BACKGROUND):
            live = {"cur": LiveSession(status, status_since=NOW - 600, pid=None)}
            self.assertFalse(self.run_centre(table(centre_row()), self.provider(live))[0], status)

    def test_a_centre_with_a_child_job_is_kept_and_an_unreadable_table_keeps_it_too(self) -> None:
        busy_child = self.provider(idle_live(NOW - 600, pid=77))
        self.assertFalse(self.run_centre(table(centre_row()), busy_child, children=lambda: {77: [88]})[0])
        self.assertFalse(self.run_centre(table(centre_row()), self.provider(idle_live(NOW - 600, pid=77)),
                                         children=lambda: None)[0])

    def test_a_centre_without_a_live_marker_is_kept(self) -> None:
        self.assertFalse(self.run_centre(table(centre_row()), self.provider({}))[0])

    def test_a_pinned_centre_is_kept(self) -> None:
        pins_mod.flip_pin(self.pins_file, "claude", "cur")
        self.assertFalse(self.run_centre(table(centre_row()))[0])

    def test_a_viewer_or_a_centre_without_a_conversation_is_kept(self) -> None:
        self.assertFalse(self.run_centre(table(centre_row(role="viewer")))[0])
        self.assertFalse(self.run_centre(table(centre_row(conv="")))[0])

    def test_client_input_within_the_ttl_keeps_the_centre(self) -> None:
        stored_old = {"@agy_input": str(int(NOW - 1000))}  # the stored time is old; only the live client is recent
        self.assertFalse(self.run_centre(table(centre_row()), options=stored_old, clients=f"{int(NOW - 30)} /dev/pts/3")[0])
        self.assertFalse(self.run_centre(table(centre_row()), options={"@agy_input": str(int(NOW - 30))})[0])

    def test_client_input_older_than_the_ttl_does_not_keep_the_centre(self) -> None:
        old = {"@agy_input": str(int(NOW - 1000))}
        self.assertTrue(self.run_centre(table(centre_row()), options=old)[0])

    def test_typed_text_in_the_box_keeps_the_centre(self) -> None:
        self.assertFalse(self.run_centre(table(centre_row()), provider=self.provider(name="claude"), screen=TYPED_BOX)[0])

    def test_an_unreadable_screen_keeps_the_centre(self) -> None:
        self.assertFalse(self.run_centre(table(centre_row()), screen="")[0])

    def test_an_agent_without_a_known_box_keeps_the_centre_even_when_the_screen_looks_empty(self) -> None:
        self.assertFalse(self.run_centre(table(centre_row()), self.provider(name="agy"), screen=EMPTY_BOX)[0])

    def test_the_recheck_refuses_when_the_centre_was_used_meanwhile(self) -> None:
        first = table(centre_row(last_used=100))
        second = table(centre_row(last_used=NOW_INT - 10))  # a switch stamped it again between the two reads
        done, fake = self.run_centre(first, tables=[first, second])
        self.assertFalse(done)
        self.assertEqual(self.killed(fake), [])

    def test_the_recheck_refuses_a_centre_that_is_no_longer_past_the_ttl(self) -> None:
        class ChangingProvider(StubProvider):
            """Idle for long at the first look; its status began a minute ago by the second."""

            def live_states(self) -> dict[str, LiveSession]:
                self.asked += 1
                return idle_live(NOW - 600) if self.asked == 1 else idle_live(NOW - 60)

        changing = ChangingProvider()
        changing.name = "claude"  # the box is read only for claude
        first = table(centre_row(last_used=NOW_INT - 600))
        done, fake = self.run_centre(first, provider=changing, tables=[first])
        self.assertFalse(done)
        self.assertEqual(self.killed(fake), [])

    def test_the_recheck_refuses_when_the_conversation_changed(self) -> None:
        first = table(centre_row(conv="cur"))
        second = table(centre_row(conv="other"))
        done, fake = self.run_centre(first, tables=[first, second])
        self.assertFalse(done)
        self.assertEqual(self.killed(fake), [])

    def test_a_pin_made_during_the_recheck_refuses_the_kill(self) -> None:
        pins_file = self.pins_file

        class PinningRunner(ScreenRunner):
            def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
                if argv[3:4] == ["capture-pane"]:
                    pins_mod.flip_pin(pins_file, "claude", "cur")  # the user pins it while the box is read
                return super().__call__(argv)

        fake = PinningRunner(options=dict(WORKSPACE_OPTIONS), pane_tables=[table(centre_row())], screen=EMPTY_BOX)
        done = tl.reclaim_centre_pane(tl.Tmux(runner=fake), self.provider(), 5.0, pins_file=pins_file)
        self.assertFalse(done)
        self.assertEqual(self.killed(fake), [])


class InputBoxColourTests(unittest.TestCase):
    """The 2 inside colour operands is not the dim attribute; only a standalone 2 sets dim, and 0 or 22 clear it."""

    def test_a_truecolour_prompt_with_an_unsent_draft_is_not_empty(self) -> None:
        screen = f"{RULE}\n\x1b[38;2;215;119;87m❯\x1b[39m my unsent draft\n{RULE}\n"
        self.assertFalse(input_box_empty(screen, "claude"))

    def test_a_256_colour_prompt_with_an_unsent_draft_is_not_empty(self) -> None:
        screen = f"{RULE}\n\x1b[38;5;2m❯\x1b[39m my unsent draft\n{RULE}\n"
        self.assertFalse(input_box_empty(screen, "claude"))

    def test_background_and_underline_colour_operands_are_not_dim_either(self) -> None:
        for code in ("48;2;2;2;2", "58;2;2;2;2", "48;5;2", "58;5;2"):
            screen = f"{RULE}\n\x1b[{code}m> draft\x1b[0m\n{RULE}\n"
            self.assertFalse(input_box_empty(screen, "claude"), code)

    def test_colon_colour_forms_are_not_dim(self) -> None:
        for code in ("38:2:215:119:87", "38:5:2", "48:2::2:2:2", "58:5:2"):
            screen = f"{RULE}\n\x1b[{code}m> draft\x1b[0m\n{RULE}\n"
            self.assertFalse(input_box_empty(screen, "claude"), code)

    def test_a_standalone_two_is_dim_even_with_colour_before_it(self) -> None:
        screen = f"{RULE}\n\x1b[38;2;215;119;87;2m> Try\x1b[0m\n{RULE}\n"
        self.assertTrue(input_box_empty(screen, "claude"))

    def test_typed_text_in_colour_is_a_draft_and_22_or_0_end_the_dim(self) -> None:
        coloured_draft = f"{RULE}\n> \x1b[38;5;2mhello\x1b[39m\n{RULE}\n"
        self.assertFalse(input_box_empty(coloured_draft, "claude"))
        draft_after_22 = f"{RULE}\n\x1b[2m> \x1b[22mhello\n{RULE}\n"
        self.assertFalse(input_box_empty(draft_after_22, "claude"))
        draft_after_0 = f"{RULE}\n\x1b[2m>\x1b[0m hello\n{RULE}\n"
        self.assertFalse(input_box_empty(draft_after_0, "claude"))


class LastInputTimeTests(unittest.TestCase):
    def test_the_first_look_starts_the_clock_and_stores_it(self) -> None:
        fake = ScreenRunner(options=dict(WORKSPACE_OPTIONS))
        seen = tl.last_input_time(tl.Tmux(runner=fake), NOW)
        self.assertEqual(seen, NOW)
        self.assertIn(["set-option", "-t", tl.SESSION_NAME, "@agy_input", str(int(NOW))], [argv[3:] for argv in fake.calls])

    def test_a_newer_client_activity_moves_the_stored_time_forward(self) -> None:
        fake = ScreenRunner(options={**WORKSPACE_OPTIONS, "@agy_input": "1000"}, clients="1500 /dev/pts/3")
        self.assertEqual(tl.last_input_time(tl.Tmux(runner=fake), NOW), 1500.0)
        self.assertIn(["set-option", "-t", tl.SESSION_NAME, "@agy_input", "1500"], [argv[3:] for argv in fake.calls])

    def test_a_detached_client_keeps_the_stored_time_without_a_write(self) -> None:
        fake = ScreenRunner(options={**WORKSPACE_OPTIONS, "@agy_input": "1500"}, clients="")
        self.assertEqual(tl.last_input_time(tl.Tmux(runner=fake), NOW), 1500.0)
        self.assertEqual([argv for argv in fake.calls if argv[3:4] == ["set-option"]], [])


class AutoExitPolicyTests(unittest.TestCase):
    def test_the_desk_is_due_at_the_timeout_and_not_before(self) -> None:
        self.assertFalse(tl.auto_exit_due(NOW, NOW - 299.0))
        self.assertTrue(tl.auto_exit_due(NOW, NOW - 300.0))
        self.assertEqual(tl.AUTO_EXIT_SECONDS, 300.0)

    def test_the_timeout_can_be_given(self) -> None:
        self.assertTrue(tl.auto_exit_due(NOW, NOW - 20.0, timeout=20.0))


class AutoExitPassTests(unittest.TestCase):
    """The Right pane's pass: stop the desk once no conversation pane is alive and no input has come for the timeout."""

    def setUp(self) -> None:
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.slave = slave
        self.kill = mock.patch.object(app_mod, "kill_workspace", return_value=True).start()
        self.addCleanup(mock.patch.stopall)
        self.clock = mock.patch.object(app_mod.time, "time", return_value=NOW).start()
        self.monotonic = mock.patch.object(app_mod.time, "monotonic", return_value=500.0).start()

    def make(self, rows: list[tuple[str, ...]], *, auto: bool = True, last_input: float = NOW - 400) -> app_mod.App:
        fake = ScreenRunner(options={**WORKSPACE_OPTIONS, "@agy_input": str(int(last_input))}, pane_tables=[rows])
        app = app_mod.App(interval=60.0, fd=self.slave, mode="right", state_path=Path(tempfile.gettempdir()) / "unused-active.json",
                          tmux=tl.Tmux(runner=fake), reclaim=True)
        app.auto_exit = auto
        app._live_seen = NOW - 400
        app._auto_exit_next = 0.0
        return app

    def test_a_quiet_desk_with_no_conversation_pane_stops_after_the_timeout(self) -> None:
        app = self.make([pane_row("%0", "@0"), pane_row("%2", "@0")], last_input=NOW - 400)
        app._auto_exit_pass()
        self.kill.assert_called_once()
        self.assertFalse(app._running)

    def test_a_live_conversation_pane_blocks_the_stop(self) -> None:
        rows = [pane_row("%0", "@0"), centre_row(), pane_row("%2", "@0")]
        app = self.make(rows, last_input=NOW - 400)
        app._auto_exit_pass()
        self.kill.assert_not_called()
        self.assertEqual(app._live_seen, NOW)  # the clock restarts while a pane lives

    def test_a_recent_input_blocks_the_stop(self) -> None:
        app = self.make([pane_row("%0", "@0"), pane_row("%2", "@0")], last_input=NOW - 60)
        app._auto_exit_pass()
        self.kill.assert_not_called()

    def test_the_setting_off_or_another_pane_never_stops_the_desk(self) -> None:
        self.make([pane_row("%0", "@0"), pane_row("%2", "@0")], auto=False, last_input=NOW - 400)._auto_exit_pass()
        app = self.make([pane_row("%0", "@0"), pane_row("%2", "@0")], last_input=NOW - 400)
        app.mode = "left"
        app._auto_exit_pass()
        self.kill.assert_not_called()

    def test_the_check_is_throttled(self) -> None:
        app = self.make([pane_row("%0", "@0"), pane_row("%2", "@0")], last_input=NOW - 60)
        app._auto_exit_pass()
        self.assertEqual(app._auto_exit_next, 500.0 + app_mod.AUTO_EXIT_CHECK_SECONDS)


if __name__ == "__main__":
    unittest.main()
