"""desk-cli transcript viewer: the centre pane shows a conversation's transcript and starts no CLI until it is resumed.

Covers the tmux side (switch shows, resume starts, the runner hands the centre back, a missing centre is restored,
the viewer is never reclaimed or stamped), the runner's after-exit path, the viewer's rendering and mouse hit test,
and the viewer's keys. Tmux is faked by ``ViewerFakeTmux``; no test touches a real tmux server or the user's files.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import desk as desk_mod  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk import ui as ui_mod  # noqa: E402
from cli_agent_desk.active_state import ActiveState, now_iso, read_active_state, write_active_state  # noqa: E402
from cli_agent_desk.app import App  # noqa: E402
from cli_agent_desk.data import ConversationSummary  # noqa: E402
from cli_agent_desk.models import TranscriptMessage  # noqa: E402
from cli_agent_desk.providers import get_provider  # noqa: E402
from cli_agent_desk.ui import ViewState, hit_test, render_pane  # noqa: E402
from helpers import conv as summary  # noqa: E402

T0 = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
TWO_PROVIDERS = lambda name: "/x/" + name  # noqa: E731


def conversation(cid: str, provider: str, alive: bool = False) -> ConversationSummary:
    return replace(summary(cid, "/w/one", title=f"Title {cid}", last_modified_time=T0, is_alive=alive), provider=provider)


def session_options(prefix: str = "desk_cli") -> dict[str, str]:
    return {f"@{prefix}_win": "@0", f"@{prefix}_left": "%0", f"@{prefix}_center": "%1", f"@{prefix}_right": "%2",
            f"@{prefix}_left_w": "36", f"@{prefix}_right_w": "36"}


def setUpModule() -> None:
    """Caches (the claude index among them) go to a temporary directory, never the user's ~/.cache."""
    tmp = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(tmp.cleanup)
    env = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": tmp.name, "XDG_CONFIG_HOME": tmp.name})
    env.start()
    unittest.addModuleCleanup(env.stop)


class ViewerFakeTmux:
    """A small model of the desk's tmux: panes with their options and window, session options, and the commands the
    viewer code runs. ``argv`` is split on ``;`` so chained commands take effect in order."""

    def __init__(self, options: dict[str, str], panes: list[dict]) -> None:
        self.options = dict(options)
        self.panes = {pane["pane_id"]: {"width": 66, "dead": False, "conv": "", "last_used": 0, "provider": "",
                                        "role": "", "window": "@0", **pane} for pane in panes}
        self.calls: list[list[str]] = []
        self.killed: list[str] = []
        self._next = 100
        self.invocations: list[list[str]] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        out = ""
        code = 0
        self.invocations.append(list(argv[3:]))
        for args in self._commands(argv[3:]):
            self.calls.append(args)
            text, status = self._run(args)
            out = text if text else out
            code = status or code
        return subprocess.CompletedProcess(argv, code, out + "\n", "")

    def _commands(self, args: list[str]) -> list[list[str]]:
        commands, current = [], []
        for token in args:
            if token == ";":
                commands.append(current)
                current = []
            else:
                current.append(token)
        commands.append(current)
        return [command for command in commands if command]

    def _run(self, args: list[str]) -> tuple[str, int]:
        command = args[0]
        if command == "has-session":
            return "", 1
        if command == "show-options":
            return self.options.get(args[-1], ""), 0
        if command == "display-message":
            fmt = args[-1]
            if "#{window_id}" in fmt:
                return self._pane_window(args[args.index("-t") + 1]), 0
            if "#{window_width}" in fmt:
                return "140", 0
            return "\t".join(self.options.get(name, "") for name in self._names(fmt)), 0
        if command == "list-panes":
            fmt = args[args.index("-F") + 1]
            if "#{pane_dead}" in fmt:
                return "\n".join(self._row(pid, pane) for pid, pane in self.panes.items()), 0
            return "\n".join(f"{pid} {pane['width']} 1" for pid, pane in self.panes.items()
                             if pane["window"] == self._pane_window(args[args.index("-t") + 1])), 0
        if command in ("new-window", "new-session", "split-window"):
            new = f"%{self._next}"
            self._next += 1
            window = f"@{self._next}" if command != "split-window" else self._pane_window(args[args.index("-t") + 1])
            self.panes[new] = {"width": 40, "dead": False, "conv": "", "last_used": 0, "provider": "", "role": "",
                               "window": window}
            return new, 0
        if command == "set-option" and "-p" in args:
            pane = self.panes[args[args.index("-t") + 1]]
            name, value = args[-2], args[-1]
            field = {"role": "role", "conv": "conv", "provider": "provider", "last_used": "last_used"}
            key = next((field[k] for k in field if name.endswith(f"_{k}")), None)
            if key is not None:
                pane[key] = int(value) if key == "last_used" and value.isdigit() else value
            return "", 0
        if command == "set-option":
            self.options[args[-2]] = args[-1]
            return "", 0
        if command == "swap-pane":
            source, target = args[args.index("-s") + 1], args[args.index("-t") + 1]
            a, b = self.panes[source], self.panes[target]
            a["window"], b["window"] = b["window"], a["window"]
            return "", 0
        if command == "kill-pane":
            pane_id = args[args.index("-t") + 1]
            self.killed.append(pane_id)
            self.panes.pop(pane_id, None)
            return "", 0
        return "", 0

    def _names(self, fmt: str) -> list[str]:
        return [part.split("}")[0] for part in fmt.split("#{")[1:]]

    def _pane_window(self, pane_id: str) -> str:
        return self.panes[pane_id]["window"] if pane_id in self.panes else "@0"

    def _row(self, pane_id: str, pane: dict) -> str:
        return "\t".join([pane_id, pane["window"], "1" if pane["dead"] else "0", pane["conv"],
                          str(pane["last_used"] or ""), pane["provider"], pane["role"]])

    def ran(self, command: str) -> list[list[str]]:
        return [args for args in self.calls if args and args[0] == command]


def desk_tmux(panes: list[dict], options: dict[str, str] | None = None) -> tuple[tl.Tmux, ViewerFakeTmux]:
    fake = ViewerFakeTmux(session_options() if options is None else options, panes)
    return tl.Tmux(runner=fake, names=desk_mod.DESK_CLI_TMUX), fake


VIEWER = {"pane_id": "%9", "window": "@5", "role": tl.VIEWER_ROLE, "width": 140}
CLI_IN_CENTRE = {"pane_id": "%1", "window": "@0", "conv": "cur", "provider": "claude", "last_used": 100, "width": 66}
LEFT = {"pane_id": "%0", "window": "@0", "width": 36}
RIGHT = {"pane_id": "%2", "window": "@0", "width": 36}


class ViewerBridgeTests(unittest.TestCase):
    """A viewer desk: a conversation with no live pane is only shown, and ``resume`` starts its CLI."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = Path(self._tmp.name) / "active.json"
        self.profile = desk_mod.desk_cli_profile(default="claude", which=TWO_PROVIDERS)

    def bridge(self, tmux: tl.Tmux) -> tl.TmuxBridge:
        return tl.TmuxBridge(tmux, self.state_path, "%1", profile=self.profile)

    def test_a_conversation_with_no_live_pane_is_only_shown(self) -> None:
        tmux, fake = desk_tmux([LEFT, CLI_IN_CENTRE, RIGHT, VIEWER])
        with mock.patch.object(tl, "reclaim_hidden"):
            self.bridge(tmux).switch(conversation("shared", "claude"), "/w/one", ["shared"])
        self.assertEqual(fake.ran("new-window"), [])  # no CLI process is started
        self.assertFalse(any("--center-runner" in " ".join(args) for args in fake.calls))
        self.assertIn(["swap-pane", "-d", "-s", "%9", "-t", "%1"], fake.calls)  # the viewer takes the centre
        self.assertEqual(fake.options[tmux.names.opt("center")], "%9")
        self.assertEqual(read_active_state(self.state_path).conversation_id, "shared")
        self.assertGreater(fake.panes["%1"]["last_used"], 100)  # the CLI pane left behind is stamped, so it can be reclaimed

    def test_a_conversation_with_a_live_pane_swaps_that_pane_in(self) -> None:
        parked = {"pane_id": "%10", "window": "@5", "conv": "shared", "provider": "claude", "last_used": 50}
        tmux, fake = desk_tmux([LEFT, CLI_IN_CENTRE, RIGHT, VIEWER, parked])
        with mock.patch.object(tl, "reclaim_hidden"):
            self.bridge(tmux).switch(conversation("shared", "claude"), "/w/one", ["shared"])
        self.assertEqual(fake.ran("new-window"), [])
        self.assertIn(["swap-pane", "-d", "-s", "%10", "-t", "%1"], fake.calls)

    def test_resume_starts_the_cli_and_parks_the_viewer(self) -> None:
        tmux, fake = desk_tmux([LEFT, CLI_IN_CENTRE, RIGHT, VIEWER])
        with mock.patch.object(tl, "reclaim_hidden"):
            self.bridge(tmux).resume(conversation("shared", "claude"), ["shared"])
        starts = fake.ran("new-window")
        self.assertEqual(len(starts), 1)
        command = " ".join(starts[0])
        self.assertIn("--center-runner", command)
        self.assertIn("--conv shared", command)
        self.assertIn("--back-to-viewer", command)  # the runner hands the centre back when the CLI exits
        self.assertNotIn("%9", fake.killed)  # the viewer is parked, not killed
        self.assertNotEqual(fake.panes["%9"]["window"], "@0")  # ... and sits in a hidden window

    def test_the_viewer_is_never_reclaimed_in_a_single_provider_desk(self) -> None:
        # With one provider a pane without a provider option counts as a conversation pane; the viewer must not.
        parked_old = {"pane_id": "%3", "window": "@6", "conv": "old", "provider": "claude", "last_used": 60}
        tmux, fake = desk_tmux([LEFT, CLI_IN_CENTRE, RIGHT, VIEWER, parked_old])
        fake.panes["%9"]["last_used"] = 50  # even a stamped viewer is kept
        providers = {"claude": _IdleProvider()}
        tl.reclaim_hidden(tmux, providers["claude"], idle_ttl=0, idle_cap=0, providers=providers,
                          children=lambda: {}, pins_file=Path(self._tmp.name) / "pins.json")
        self.assertIn("%3", fake.killed)
        self.assertNotIn("%9", fake.killed)

    def test_stamp_centre_pane_skips_the_viewer(self) -> None:
        tmux, fake = desk_tmux([LEFT, RIGHT, {"pane_id": "%1", "window": "@0", "role": tl.VIEWER_ROLE}])
        tl.stamp_centre_pane(tmux, "abc", "claude")
        self.assertEqual([args for args in fake.calls if args[0] == "set-option"], [])

    def test_conv_has_pane_ignores_the_viewer(self) -> None:
        tmux, _fake = desk_tmux([LEFT, RIGHT, {"pane_id": "%1", "window": "@0", "role": tl.VIEWER_ROLE}])
        self.assertFalse(tl.conv_has_pane(tmux, "abc", "claude"))

    def test_restore_centre_puts_a_viewer_back_at_the_saved_widths(self) -> None:
        tmux, fake = desk_tmux([LEFT, RIGHT, VIEWER], options={**session_options(), "@desk_cli_center": "%1"})
        restored = tl.restore_centre(tmux, "viewer-command")
        self.assertTrue(restored)
        split = fake.ran("split-window")[0]
        self.assertEqual(split[split.index("-t") + 1], "%0")  # between the sidebar and the context monitor
        self.assertIn(["resize-pane", "-t", "%0", "-x", "36"], fake.calls)
        self.assertIn(["resize-pane", "-t", "%2", "-x", "36"], fake.calls)
        self.assertNotIn("%9", fake.panes)  # the stale parked viewer is replaced
        new_centre = fake.options[tmux.names.opt("center")]
        self.assertTrue(new_centre.startswith("%"))

    def test_restore_centre_does_nothing_while_the_centre_is_there(self) -> None:
        tmux, fake = desk_tmux([LEFT, CLI_IN_CENTRE, RIGHT, VIEWER])
        self.assertFalse(tl.restore_centre(tmux, "viewer-command"))
        self.assertEqual(fake.ran("split-window"), [])

    def test_return_to_viewer_swaps_the_viewer_in_only_while_the_runner_still_holds_the_centre(self) -> None:
        runner_pane = {"pane_id": "%1", "window": "@0", "conv": "cur", "provider": "claude", "last_used": 100}
        tmux, fake = desk_tmux([LEFT, runner_pane, RIGHT, VIEWER])
        self.assertTrue(tl.return_to_viewer(tmux, "%1"))
        # tmux checks the centre when it runs the swap, so a switch made meanwhile is not undone
        self.assertIn(["if-shell", "-t", "desk-cli", "-F", "#{==:#{@desk_cli_center},%1}",
                       "swap-pane -d -s %9 -t %1 ; set-option -t desk-cli @desk_cli_center %9"], fake.calls)
        self.assertEqual(fake.ran("swap-pane"), [])

    def test_return_to_viewer_without_a_parked_viewer_leaves_the_restore_to_the_sidebar(self) -> None:
        runner_pane = {"pane_id": "%1", "window": "@0", "conv": "cur", "provider": "claude", "last_used": 100}
        tmux, fake = desk_tmux([LEFT, runner_pane, RIGHT])
        self.assertFalse(tl.return_to_viewer(tmux, "%1"))
        self.assertEqual(fake.ran("new-window"), [])
        self.assertEqual(fake.ran("if-shell"), [])

    def test_return_to_viewer_leaves_a_parked_pane_alone(self) -> None:
        tmux, fake = desk_tmux([LEFT, CLI_IN_CENTRE, RIGHT, VIEWER, {"pane_id": "%5", "window": "@6"}])
        self.assertFalse(tl.return_to_viewer(tmux, "%5"))
        self.assertEqual(fake.ran("if-shell"), [])

    def test_restore_centre_trusts_the_window_over_a_stale_centre_option(self) -> None:
        # the centre option still names the viewer that a swap has just put elsewhere: the window holds the CLI
        tmux, fake = desk_tmux([LEFT, CLI_IN_CENTRE, RIGHT], options={**session_options(), "@desk_cli_center": "%9"})
        self.assertFalse(tl.restore_centre(tmux, "viewer-command"))
        self.assertEqual(fake.ran("split-window"), [])
        self.assertEqual(fake.killed, [])

    def test_restore_centre_splits_the_wider_side_so_a_narrow_left_pane_cannot_fail_the_restore(self) -> None:
        tmux, fake = desk_tmux([dict(LEFT, width=21), dict(RIGHT, width=118)])  # the dead centre went to the right pane
        self.assertTrue(tl.restore_centre(tmux, "viewer-command"))
        split = fake.ran("split-window")[0]
        self.assertEqual(split[split.index("-t") + 1], "%2")
        self.assertIn("-b", split)
        self.assertNotIn("-l", split)

    def test_a_viewer_swap_and_its_centre_option_are_one_tmux_call(self) -> None:
        tmux, fake = desk_tmux([LEFT, CLI_IN_CENTRE, RIGHT, VIEWER])
        with mock.patch.object(tl, "reclaim_hidden"):
            self.bridge(tmux).switch(conversation("shared", "claude"), "/w/one", ["shared"])
        swaps = [call for call in fake.invocations if call[:1] == ["swap-pane"]]
        self.assertEqual(len(swaps), 1)
        self.assertEqual(swaps[0][6:], [";", "set-option", "-t", "desk-cli", "@desk_cli_center", "%9"])

    def test_a_new_session_restores_a_missing_centre_before_its_cli_starts(self) -> None:
        tmux, fake = desk_tmux([LEFT, RIGHT])  # the centre is gone; the options still name it
        with mock.patch.object(tl, "reclaim_hidden"):
            self.bridge(tmux).switch(None, "/w/one", [], provider="claude")
        names = [call[0] for call in fake.calls]
        self.assertIn("split-window", names)  # the viewer comes back first ...
        self.assertLess(names.index("split-window"), names.index("new-window"))  # ... then the CLI starts beside it

    def test_a_new_session_is_refused_when_the_centre_cannot_be_restored(self) -> None:
        tmux, fake = desk_tmux([])  # no side pane either: nothing to restore beside
        with self.assertRaises(tl.TmuxError):
            self.bridge(tmux).switch(None, "/w/one", [], provider="claude")
        self.assertEqual(fake.ran("new-window"), [])

    def test_a_fresh_session_is_adopted_before_its_live_pane_is_looked_up(self) -> None:
        fresh = {"pane_id": "%1", "window": "@0", "conv": "", "provider": "claude", "last_used": 100}
        tmux, fake = desk_tmux([LEFT, fresh, RIGHT, VIEWER])
        write_active_state(ActiveState("fresh-1", "/w/one", "Title fresh-1", now_iso(), (), provider="claude"),
                           self.state_path)
        with mock.patch.object(tl, "reclaim_hidden"):
            self.bridge(tmux).switch(conversation("fresh-1", "claude"), "/w/one", ["fresh-1"])
        self.assertIn(["set-option", "-p", "-t", "%1", "@desk_cli_conv", "fresh-1"], fake.calls)
        self.assertEqual(fake.ran("new-window"), [])
        self.assertFalse(any("%9" in call for call in fake.ran("swap-pane")))  # the viewer is not swapped over it

    def test_the_viewer_command_forwards_only_the_idle_cap_named_on_the_command_line(self) -> None:
        command = tl.viewer_command(Path("/s/active.json"), 15.0, None, None, "sock", self.profile, idle_cap=10)
        self.assertIn("--idle-cap 10", command)
        tmux = tl.Tmux(runner=ViewerFakeTmux({}, []), names=desk_mod.DESK_CLI_TMUX)
        named = tl.TmuxBridge(tmux, self.state_path, "%1", profile=self.profile, idle_cap=10, pane_idle_cap=10)
        self.assertIn("--idle-cap 10", named._viewer_command())
        saved = tl.TmuxBridge(tmux, self.state_path, "%1", profile=self.profile, idle_cap=10)
        self.assertNotIn("--idle-cap", saved._viewer_command())  # the viewer then reads config.json itself

    def test_the_viewer_starts_new_conversations_with_the_primary_provider(self) -> None:
        fake = ViewerFakeTmux({}, [])
        with mock.patch.object(tl, "reclaim_hidden"):
            tl.create_workspace(tl.Tmux(runner=fake, names=desk_mod.DESK_CLI_TMUX), 120, 35, "abc", "/w/one",
                                self.state_path, 15, profile=self.profile, viewer=True, provider=get_provider("agy"))
        centre = next(" ".join(call) for call in fake.ran("split-window") if "--pane center" in " ".join(call))
        self.assertIn("--provider claude", centre)  # the desk's primary, not the newest conversation's agy
        self.assertNotIn("--provider agy", centre)

    def test_centre_command_asks_a_viewer_desk_to_hand_the_centre_back(self) -> None:
        self.assertIn("--back-to-viewer", tl.center_command("abc", "/w", profile=self.profile))
        plain = desk_mod.desk_cli_profile(default="claude", which=TWO_PROVIDERS)
        plain = replace(plain, viewer=False)
        self.assertNotIn("--back-to-viewer", tl.center_command("abc", "/w", profile=plain))

    def test_create_workspace_starts_the_viewer_in_the_centre(self) -> None:
        fake = ViewerFakeTmux({}, [])
        with mock.patch.object(tl, "reclaim_hidden"):
            tl.create_workspace(tl.Tmux(runner=fake, names=desk_mod.DESK_CLI_TMUX), 120, 35, "abc", "/w/one",
                                self.state_path, 15, profile=self.profile, viewer=True)
        splits = fake.ran("split-window")
        centre = next(" ".join(args) for args in splits if "--pane" in " ".join(args))
        self.assertIn("--pane center", centre)
        self.assertFalse(any("--center-runner" in " ".join(args) for args in splits))
        self.assertTrue(any(args[-2:-1] == ["@desk_cli_role"] and args[-1] == tl.VIEWER_ROLE for args in fake.ran("set-option")))

    def test_ensure_workspace_opens_the_viewer_only_when_there_are_conversations(self) -> None:
        for conversations, expect_viewer in (([conversation("abc", "claude")], True), ([], False)):
            fake = ViewerFakeTmux({}, [])
            with self.subTest(conversations=len(conversations)), \
                    mock.patch.object(tl, "load_conversations", return_value=conversations), \
                    mock.patch.object(tl, "reclaim_hidden"):
                tl.ensure_workspace(tl.Tmux(runner=fake, names=desk_mod.DESK_CLI_TMUX), 120, 35, 15, self.state_path,
                                    profile=self.profile)
            centre = " ".join(fake.ran("split-window")[0])  # the first split is the centre pane
            self.assertEqual("--pane center" in centre, expect_viewer)
            self.assertEqual("--center-runner" in centre, not expect_viewer)


class _IdleProvider:
    """Stand-in provider for reclaim: no live sessions, status times reported."""

    name = "claude"
    reports_status_since = True

    def live_states(self) -> dict:
        return {}


class ViewerRenderTests(unittest.TestCase):
    def state(self, pinned: ConversationSummary | None) -> ViewState:
        state = ViewState()
        state.pinned = pinned
        state.transcript = ([], None)
        state.focus = "center"
        return state

    def test_the_resume_bar_is_the_row_above_the_hint_and_takes_the_whole_width(self) -> None:
        state = self.state(conversation("shared", "claude"))
        lines = render_pane("center", state, 70, 12).split("\n")
        self.assertIn(ui_mod.RESUME_LABEL, lines[10])
        self.assertIn("n new", lines[11])
        self.assertNotIn(ui_mod.RESUME_LABEL, lines[1])  # the header keeps the title and the info only
        self.assertIn("shared", lines[1])
        for x in (0, 35, 69):
            self.assertEqual(hit_test(state, 70, 12, x, 10, pane="center").kind, "resume")
        self.assertEqual(hit_test(state, 70, 12, 0, 1, pane="center").kind, "center")
        self.assertEqual(hit_test(state, 70, 12, 0, 11, pane="center").kind, "center")

    def test_the_resume_bar_stays_on_screen_in_short_panes(self) -> None:
        state = self.state(conversation("shared", "claude"))
        for height, bar_row in ((1, 0), (2, 1), (3, 2), (4, 2)):
            with self.subTest(height=height):
                lines = render_pane("center", state, 70, height).split("\n")
                self.assertIn(ui_mod.RESUME_LABEL, lines[bar_row])
                self.assertEqual(hit_test(state, 70, height, 5, bar_row, pane="center").kind, "resume")

    def test_scrolling_back_moves_the_transcript_above_the_bar_and_keeps_the_bar(self) -> None:
        state = self.state(conversation("shared", "claude"))
        state.transcript = ([TranscriptMessage(i, "user", f"message number {i}", None) for i in range(1, 30)], None)
        newest = render_pane("center", state, 70, 12).split("\n")
        self.assertIn("message number 29", "\n".join(newest[:10]))  # the newest message is right above the bar
        state.transcript_scroll = 5
        scrolled = render_pane("center", state, 70, 12).split("\n")
        self.assertIn(ui_mod.RESUME_LABEL, scrolled[10])
        self.assertNotIn("message number 29", "\n".join(scrolled))
    def test_the_viewer_says_so_when_nothing_is_selected(self) -> None:
        text = render_pane("center", self.state(None), 70, 8)
        self.assertIn("No conversation selected", text)

    def test_the_standalone_centre_is_unchanged(self) -> None:
        item = conversation("shared", "claude")
        state = ViewState(conversations=[item])
        state.selected = 1  # row 0 is the New row
        rows = ui_mod._center_panel(state, 70, 12, datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc))
        self.assertFalse(any(ui_mod.RESUME_LABEL in "".join(seg for seg, _codes in segs) for segs, _base in rows))


class ViewerKeysTests(unittest.TestCase):
    """The viewer's keys and its resume confirmation, with a recording bridge and a faked tmux."""

    class RecordingBridge:
        def __init__(self) -> None:
            self.resumed: list[str] = []
            self.switched: list[tuple] = []

        def switch(self, item, workspace, known_ids, provider=None) -> None:
            self.switched.append((item, workspace, provider))

        def resume(self, item, known_ids) -> None:
            self.resumed.append(item.conversation_id)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = Path(self._tmp.name) / "active.json"
        self.item = conversation("shared", "claude", alive=True)  # running somewhere, not in this desk
        write_active_state(ActiveState("shared", "/w/one", "Title shared", now_iso(), (), provider="claude"),
                           self.state_path)
        self.bridge = self.RecordingBridge()
        tmux, _fake = desk_tmux([LEFT, CLI_IN_CENTRE, RIGHT, VIEWER])
        self.tmux = tmux
        patches = [
            mock.patch.object(app_mod, "reload_state", side_effect=self._reload),
            mock.patch.object(app_mod.App, "_transcript", return_value=([], None)),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        profile = desk_mod.desk_cli_profile(default="claude", which=TWO_PROVIDERS)
        # ``--provider claude`` was named, so the desk's new-session provider is claude whatever config.json says.
        self.app = App(interval=15.0, fd=os.open(os.devnull, os.O_RDWR), mode="center", bridge=self.bridge,
                       state_path=self.state_path, tmux=tmux, profile=profile,
                       pins_file=Path(self._tmp.name) / "pins.json", explicit=frozenset({"provider"}))
        self.addCleanup(os.close, self.app.fd)
        self.app._sync()

    def _reload(self, state, provider=None, providers=None) -> None:
        state.conversations = [self.item]

    def test_enter_warns_once_for_a_conversation_running_elsewhere_then_resumes(self) -> None:
        self.app._handle_key("\r")
        self.assertEqual(self.bridge.resumed, [])
        self.assertIn("running elsewhere", self.app.state.message)
        self.app._handle_key("\r")
        self.assertEqual(self.bridge.resumed, ["shared"])

    def test_enter_resumes_a_conversation_that_is_not_running_at_once(self) -> None:
        self.item = conversation("shared", "claude", alive=False)
        self.app.state.conversations = [self.item]
        self.app._sync()
        self.app._handle_key("\r")
        self.assertEqual(self.bridge.resumed, ["shared"])

    def test_n_starts_a_new_conversation_in_the_viewed_folder(self) -> None:
        self.app._handle_key("n")
        item, workspace, provider = self.bridge.switched[-1]
        self.assertIsNone(item)
        self.assertEqual(workspace, "/w/one")
        self.assertEqual(provider, "claude")

    def test_arrow_and_capital_keys_scroll_the_transcript(self) -> None:
        self.app._handle_key("K")
        self.assertEqual(self.app.state.transcript_scroll, app_mod.SCROLL_STEP)
        self.app._handle_key("down")
        self.assertEqual(self.app.state.transcript_scroll, app_mod.SCROLL_STEP - 1)

    def test_the_function_keys_still_toggle_the_side_panes(self) -> None:
        with mock.patch.object(app_mod, "toggle_pane") as toggle:
            self.app._handle_key("f2")
        toggle.assert_called_once()
        self.assertEqual(toggle.call_args.args[1], "left")

    def test_the_viewer_follows_the_state_file(self) -> None:
        other = conversation("other", "claude")
        self.item = other
        self.app.state.conversations = [other]
        write_active_state(ActiveState("other", "/w/one", "Title other", now_iso(), (), provider="claude"),
                           self.state_path)
        later = time.time_ns() + 5_000_000_000  # file times are coarse: make the switch visibly newer
        os.utime(self.state_path, ns=(later, later))
        self.app._sync()
        self.assertEqual(self.app.state.pinned.conversation_id, "other")

    def test_a_parked_viewer_ignores_the_keys_queued_in_its_terminal(self) -> None:
        self.bridge.owns_centre = lambda pane_id: False
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%9"}):
            self.app._handle_key("n")
            self.app._handle_key("\r")
        self.assertEqual(self.bridge.switched, [])
        self.assertEqual(self.bridge.resumed, [])

    def test_a_viewer_that_holds_the_centre_acts_on_its_keys(self) -> None:
        self.bridge.owns_centre = lambda pane_id: True
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%9"}):
            self.app._handle_key("n")
        self.assertEqual(len(self.bridge.switched), 1)


class SidebarClickTests(unittest.TestCase):
    """desk-cli sidebar: one click shows a conversation in the viewer, a double click (or Enter) resumes it."""

    class ClickBridge:
        def __init__(self) -> None:
            self.calls: list[tuple[str | None, str]] = []

        def switch(self, item, workspace, known_ids, provider=None) -> None:
            self.calls.append((item.conversation_id if item else None, "switch"))

        def resume(self, item, known_ids) -> None:
            self.calls.append((item.conversation_id, "resume"))

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root), "XDG_CACHE_HOME": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        size = mock.patch.object(app_mod.App, "_size", return_value=(40, 30))
        size.start()
        self.addCleanup(size.stop)
        self.bridge = self.ClickBridge()
        self.tmux_fake = ViewerFakeTmux(session_options(), [LEFT, RIGHT, VIEWER])
        self.tmux = tl.Tmux(runner=self.tmux_fake, names=desk_mod.DESK_CLI_TMUX)

    def app(self, profile=None, running_elsewhere: bool = False) -> App:
        profile = profile or desk_mod.desk_cli_profile(default="claude", which=TWO_PROVIDERS)
        app = App(interval=15.0, fd=os.open(os.devnull, os.O_RDWR), mode="left", bridge=self.bridge, tmux=self.tmux,
                  profile=profile, state_path=self.root / "active.json", pins_file=self.root / "pins.json")
        self.addCleanup(os.close, app.fd)
        app.state.conversations = [
            replace(conversation("c1", "claude", alive=running_elsewhere), title="Claude talk"),
            replace(conversation("g1", "agy"), title="Agy talk"),
        ]
        return app

    @staticmethod
    def index_of(app: App, title: str) -> int:
        item = next(each for each in app.state.conversations if each.title == title)
        return ui_mod.visible_items(app.state).index(item)

    def test_a_single_click_shows_after_a_short_delay_and_keeps_the_focus_here(self) -> None:
        app = self.app()
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%0"}):
            app._click_item(self.index_of(app, "Agy talk"))
            app._fire_due_view(now=time.monotonic())
            self.assertEqual(self.bridge.calls, [])  # still inside the delay
            app._fire_due_view(now=time.monotonic() + 1.0)
        self.assertEqual(self.bridge.calls, [("g1", "switch")])  # shown, no CLI started
        self.assertIn(["select-pane", "-t", "%0"], self.tmux_fake.calls)  # the sidebar keeps the keyboard

    def test_a_quick_double_click_resumes_without_showing_the_transcript(self) -> None:
        app = self.app()
        index = self.index_of(app, "Agy talk")
        app._click_item(index)
        app._click_item(index)
        app._fire_due_view(now=time.monotonic() + 1.0)
        self.assertEqual(self.bridge.calls, [("g1", "resume")])

    def test_a_slow_switch_does_not_break_the_double_click(self) -> None:
        app = self.app()
        index = self.index_of(app, "Agy talk")
        clock = [100.0]
        show = self.bridge.switch

        def slow_switch(*args, **kwargs) -> None:
            clock[0] += 2.0  # the second click waits in the input buffer while the switch runs
            show(*args, **kwargs)

        self.bridge.switch = slow_switch
        with mock.patch.object(app_mod.time, "monotonic", side_effect=lambda: clock[0]):
            app._click_item(index)
            clock[0] += 0.3
            app._fire_due_view()
            app._click_item(index)
        self.assertEqual(self.bridge.calls, [("g1", "switch"), ("g1", "resume")])

    def test_rapid_clicks_across_rows_show_only_the_last_one(self) -> None:
        app = self.app()
        for title in ("Claude talk", "Agy talk", "Claude talk"):
            app._click_item(self.index_of(app, title))
        app._fire_due_view(now=time.monotonic() + 1.0)
        self.assertEqual(self.bridge.calls, [("c1", "switch")])

    def test_enter_on_the_selected_row_resumes_it(self) -> None:
        app = self.app()
        app.state.selected = self.index_of(app, "Agy talk")
        app._handle_key("\r")
        self.assertEqual(self.bridge.calls, [("g1", "resume")])

    def test_the_new_row_launches_on_one_click(self) -> None:
        app = self.app()
        app._click_item(0)  # the New row
        self.assertEqual(self.bridge.calls, [(None, "switch")])

    def test_a_conversation_running_elsewhere_warns_on_the_first_double_click_and_resumes_on_the_next(self) -> None:
        app = self.app(running_elsewhere=True)
        index = self.index_of(app, "Claude talk")
        app._click_item(index)
        app._click_item(index)
        self.assertNotIn(("c1", "resume"), self.bridge.calls)
        self.assertIn("double-click again", app.state.message)
        app._click_item(index)
        app._click_item(index)
        self.assertEqual(self.bridge.calls[-1], ("c1", "resume"))

    def test_a_desk_without_the_viewer_keeps_its_double_click_switch(self) -> None:
        app = self.app(profile=replace(desk_mod.desk_cli_profile(default="claude", which=TWO_PROVIDERS), viewer=False))
        index = self.index_of(app, "Agy talk")
        app._click_item(index)
        self.assertEqual(self.bridge.calls, [])
        app._click_item(index)
        self.assertEqual(self.bridge.calls, [("g1", "switch")])  # the unchanged desk-claude / desk-agy behaviour


class RunnerAfterExitTests(unittest.TestCase):
    def test_after_exit_runs_once_and_the_runner_does_not_wait_for_enter(self) -> None:
        calls: list[str] = []

        def read() -> str:
            calls.append("read")
            return ""

        after = mock.Mock()
        code = tl.run_center_runner("abc", "/", runner=lambda argv, **kw: None, read_line=read,
                                    provider=_provider("claude"), after_exit=after)
        self.assertEqual(code, 0)
        after.assert_called_once()
        self.assertEqual(calls, [])


def _provider(name: str):
    from cli_agent_desk.providers import get_provider

    return get_provider(name)


if __name__ == "__main__":
    unittest.main()
