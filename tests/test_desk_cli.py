"""desk-cli (the multi-provider desk): merged list and filter, per-pane idle reclaim, explicit centre-runner provider,
the provider field in the active state, and the unchanged single-provider desks.

Tmux is faked by ``DeskFakeTmux`` below (it knows the desk-cli option prefix and the provider column); the
providers are small stand-ins, so no test depends on the Claude or agy files on this machine.
"""

from __future__ import annotations

import contextlib
import functools
import io
import json
import os
import pty
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import __main__ as cli  # noqa: E402
from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import desk as desk_mod  # noqa: E402
from cli_agent_desk import pins as pins_mod  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk import ui as ui_mod  # noqa: E402
from cli_agent_desk.active_state import ActiveState, now_iso, read_active_state, write_active_state  # noqa: E402
from cli_agent_desk.app import App, reload_state  # noqa: E402
from cli_agent_desk.data import ALL_WORKSPACES, ConversationSummary, QuotaInfo, filter_conversations, merge_conversations  # noqa: E402
from cli_agent_desk.keys import MouseEvent  # noqa: E402
from cli_agent_desk.providers import get_provider  # noqa: E402
from cli_agent_desk.providers.base import RUN_IDLE, LiveSession  # noqa: E402
from cli_agent_desk.ui import ViewState, render_pane, visible_items  # noqa: E402
from helpers import skip_state_migration  # noqa: E402

setUpModule = skip_state_migration

T0 = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
def which_all(command: str) -> str | None:
    return f"/usr/bin/{command}"


def which_only_agy(command: str) -> str | None:
    return "/usr/bin/agy" if command == "agy" else None


def conv(conv_id: str, provider: str, when: datetime | None, workspace: str = "/w/one", title: str = "") -> ConversationSummary:
    return ConversationSummary(
        conversation_id=conv_id, title=title or conv_id, preview=f"preview {conv_id}", step_count=1,
        last_modified_time=when, workspace_path=workspace, project_id="", status="", parent_conversation_id="",
        provider=provider,
    )


class DeskFakeTmux:
    """Answers the tmux calls the desk code makes: session options, pane listings, new windows and kill-pane."""

    def __init__(self, options: dict[str, str], panes: list[tuple[str, ...]]) -> None:
        self.options = options
        self.panes = panes
        self.calls: list[list[str]] = []
        self.killed: list[str] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        args = argv[3:]  # tmux -L <socket> <command> ...
        self.calls.append(args)
        command = args[0]
        out = ""
        if command == "show-options":
            out = self.options.get(args[-1], "")
        elif command == "list-panes":
            out = "\n".join("\t".join(row) for row in self.panes)
        elif command == "new-window":
            out = "%20"
        elif command == "kill-pane":
            self.killed.append(args[args.index("-t") + 1])
        return subprocess.CompletedProcess(argv, 0, out + "\n", "")

    def ran(self, command: str) -> list[list[str]]:
        return [args for args in self.calls if args and args[0] == command]


class FakeAgent:
    """Stand-in for a provider in the reclaim and merge code: a name, live run states and whether they carry status times."""

    def __init__(self, name: str, live: dict[str, LiveSession] | None = None, status_times: bool = True) -> None:
        self.name = name
        self.live = live or {}
        self.reports_status_since = status_times

    def live_states(self) -> dict[str, LiveSession]:
        return self.live


def desk_cli_profile(installed=which_all, default: str | None = "claude"):
    return desk_mod.desk_cli_profile(default=default, which=installed)


def desk_options(prefix: str = "desk_cli") -> dict[str, str]:
    return {f"@{prefix}_win": "@0", f"@{prefix}_left": "%0", f"@{prefix}_center": "%1", f"@{prefix}_right": "%2"}


class MergeAndFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.claude = [conv("c-new", "claude", T0), conv("c-old", "claude", T0 - timedelta(hours=5), "/w/two")]
        self.agy = [conv("a-mid", "agy", T0 - timedelta(hours=1)), conv("a-none", "agy", None)]

    def test_merge_puts_the_newest_first_across_providers_and_keeps_undated_records_last(self) -> None:
        merged = merge_conversations([self.claude, self.agy])
        self.assertEqual([c.conversation_id for c in merged], ["c-new", "a-mid", "c-old", "a-none"])

    def test_merge_keeps_group_order_for_equal_times(self) -> None:
        same = [conv("x", "agy", T0), conv("y", "claude", T0)]
        self.assertEqual([c.conversation_id for c in merge_conversations([same])], ["x", "y"])

    def test_provider_filter_combines_with_workspace_and_search(self) -> None:
        merged = merge_conversations([self.claude, self.agy])
        self.assertEqual(len(filter_conversations(merged, providers=())), 4)
        self.assertEqual([c.conversation_id for c in filter_conversations(merged, providers=("agy",))], ["a-mid", "a-none"])
        self.assertEqual([c.conversation_id for c in filter_conversations(merged, "/w/two", providers=("claude",))], ["c-old"])
        self.assertEqual([c.conversation_id for c in filter_conversations(merged, ALL_WORKSPACES, "preview a-", ("agy",))],
                         ["a-mid", "a-none"])

    def test_a_record_without_a_provider_is_kept_by_every_filter(self) -> None:
        legacy = conv("legacy", "", T0)
        self.assertEqual([c.conversation_id for c in filter_conversations([legacy], providers=("agy",))], ["legacy"])

    def test_view_state_lists_only_the_filtered_provider_after_the_new_row(self) -> None:
        state = ViewState(conversations=merge_conversations([self.claude, self.agy]),
                          desk_providers=("agy", "claude"), provider_filter=("claude",))
        items = visible_items(state)
        self.assertIsNone(items[0])
        self.assertEqual([item.conversation_id for item in items[1:]], ["c-new", "c-old"])


class DeskProfileTests(unittest.TestCase):
    def test_desk_cli_lists_the_installed_providers_in_registry_order(self) -> None:
        profile = desk_cli_profile()
        self.assertEqual(tuple(profile.providers), ("agy", "claude"))
        self.assertTrue(profile.multi)
        self.assertEqual(profile.bin_name, "desk-cli")
        self.assertEqual(profile.tmux.socket, "cli-agent-desk-cli")
        self.assertEqual(profile.primary.name, "claude")

    def test_desk_cli_leaves_out_a_provider_whose_cli_is_missing(self) -> None:
        profile = desk_cli_profile(which_only_agy, default=None)
        self.assertEqual(tuple(profile.providers), ("agy",))
        self.assertFalse(profile.multi)
        self.assertEqual(profile.primary.name, "agy")

    def test_no_installed_cli_is_a_clear_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "no agent CLI found"):
            desk_cli_profile(lambda command: None)

    def test_default_must_be_installed(self) -> None:
        with self.assertRaisesRegex(ValueError, "not installed"):
            desk_cli_profile(which_only_agy, default="claude")

    def test_single_desk_keeps_the_provider_names_and_directories(self) -> None:
        agy = get_provider("agy")
        profile = desk_mod.single_desk(agy)
        self.assertFalse(profile.multi)
        self.assertEqual((profile.bin_name, profile.tmux, profile.state_dir), (agy.bin_name, agy.tmux, agy.state_dir))


class ExplicitRunnerProviderTests(unittest.TestCase):
    def test_the_centre_runner_always_names_its_provider_even_for_the_default_one(self) -> None:
        words = shlex.split(tl.center_command("abc", "/w/one", provider=get_provider("agy")))
        self.assertTrue(words[3].endswith("/bin/desk-agy"), words)
        self.assertEqual(words[words.index("--provider") + 1], "agy")

    def test_desk_cli_centre_runner_runs_the_named_provider_from_the_desk_wrapper(self) -> None:
        profile = desk_cli_profile()
        words = shlex.split(tl.center_command("abc", "/w/one", provider=profile.providers["agy"], profile=profile))
        self.assertTrue(words[3].endswith("/bin/desk-cli"), words)
        self.assertIn("CLI_AGENT_DESK_CLI_IN_TMUX=1", words)
        self.assertEqual(words[words.index("--provider") + 1], "agy")
        self.assertEqual(words[words.index("--conv") + 1], "abc")

    def test_desk_cli_workspace_commands_name_no_agent_except_the_sidebar(self) -> None:
        profile = desk_cli_profile()
        right = shlex.split(tl.pane_shell_command(["--pane", "right"], provider=profile.primary, profile=profile))
        toggle = shlex.split(tl.toggle_command("zen", "sock", profile.primary, profile))
        sidebar = shlex.split(tl.pane_shell_command(["--pane", "left"], provider=profile.primary, profile=profile,
                                                    explicit_provider=True))
        self.assertNotIn("--provider", right)
        self.assertNotIn("--provider", toggle)
        self.assertTrue(toggle[1].endswith("/bin/desk-cli"), toggle)
        self.assertEqual(sidebar[sidebar.index("--provider") + 1], "claude")  # the provider the sidebar's n key starts
        self.assertIn("--tmux-socket", toggle)

    def test_single_desk_workspace_commands_are_unchanged(self) -> None:
        self.assertNotIn("--provider", shlex.split(tl.pane_shell_command(["--pane", "right"], provider=get_provider("agy"))))
        claude_right = shlex.split(tl.pane_shell_command(["--pane", "right"], provider=get_provider("claude")))
        self.assertEqual(claude_right[-2:], ["--provider", "claude"])

    def test_main_center_runner_passes_the_provider_it_was_given(self) -> None:
        runner = mock.Mock(return_value=0)
        with mock.patch.object(cli, "installed_provider_names", functools.partial(desk_mod.installed_provider_names,
                                                                                 which=which_all)), \
                mock.patch.object(cli, "desk_cli_profile", functools.partial(desk_mod.desk_cli_profile, which=which_all)), \
                mock.patch.object(cli, "run_center_runner", runner):
            code = cli.main(["--center-runner", "--conv", "abc", "--cwd", "/w/one", "--provider", "agy"], desk="desk-cli")
        self.assertEqual(code, 0)
        self.assertEqual(runner.call_args.kwargs["provider"].name, "agy")
        self.assertEqual(runner.call_args.args[0], "abc")


class PerPaneReclaimTests(unittest.TestCase):
    NOW = time.time()

    def setUp(self) -> None:
        self.hour_ago = str(int(self.NOW - 3600))

    def tmux(self, panes: list[tuple[str, ...]]) -> tuple[tl.Tmux, DeskFakeTmux]:
        fake = DeskFakeTmux(desk_options(), panes)
        return tl.Tmux(runner=fake, names=desk_mod.DESK_CLI_TMUX), fake

    def test_a_provider_without_status_times_is_never_reclaimed_by_age(self) -> None:
        no_age_rule = [tl.HiddenPane("%11", RUN_IDLE, float(self.hour_ago), age_rule=False)]
        self.assertEqual(tl.reclaim(no_age_rule, self.NOW, 300.0, idle_cap=4), [])
        with_age_rule = [tl.HiddenPane("%11", RUN_IDLE, float(self.hour_ago))]
        self.assertEqual(tl.reclaim(with_age_rule, self.NOW, 300.0, 4), ["%11"])

    def test_each_pane_follows_its_own_provider_but_the_cap_is_global(self) -> None:
        tmux, fake = self.tmux([
            ("%0", "@0", "0", "", "", ""), ("%1", "@0", "0", "cur", "100", "claude"), ("%2", "@0", "0", "", "", ""),
            ("%10", "@5", "0", "old-claude", self.hour_ago, "claude"),  # idle an hour: the age rule reclaims it
            ("%11", "@5", "0", "old-agy", self.hour_ago, "agy"),  # agy keeps no status times, so only the cap applies
            ("%12", "@5", "0", "stray", self.hour_ago, ""),  # no provider option: not a conversation pane in a multi desk
        ])
        claude = FakeAgent("claude", {"old-claude": LiveSession(RUN_IDLE, status_since=self.NOW - 3600)})
        agy = FakeAgent("agy", {"old-agy": LiveSession(RUN_IDLE)}, status_times=False)
        doomed = tl.reclaim_hidden(tmux, claude, idle_ttl=5, idle_cap=4, children=lambda: {},
                                   providers={"claude": claude, "agy": agy})
        self.assertEqual(doomed, ["%10"])
        self.assertEqual(fake.killed, ["%10"])

    def test_the_idle_cap_counts_panes_of_every_provider_together(self) -> None:
        tmux, _fake = self.tmux([
            ("%0", "@0", "0", "", "", ""), ("%1", "@0", "0", "cur", "100", "claude"), ("%2", "@0", "0", "", "", ""),
            ("%11", "@5", "0", "a1", str(int(self.NOW - 100)), "agy"),
            ("%13", "@5", "0", "a2", str(int(self.NOW - 200)), "agy"),
            ("%14", "@5", "0", "c1", str(int(self.NOW - 10)), "claude"),  # fresh: under the age limit, only the cap applies
        ])
        agy = FakeAgent("agy", {"a1": LiveSession(RUN_IDLE), "a2": LiveSession(RUN_IDLE)}, status_times=False)
        claude = FakeAgent("claude", {"c1": LiveSession(RUN_IDLE, status_since=self.NOW - 10)})
        doomed = tl.reclaim_hidden(tmux, agy, idle_ttl=5, idle_cap=1, children=lambda: {},
                                   providers={"agy": agy, "claude": claude})
        self.assertEqual(sorted(doomed), ["%11", "%13"])  # the two parked longest go, whichever provider they belong to

    def test_a_single_provider_desk_still_reclaims_panes_without_the_option(self) -> None:
        tmux = tl.Tmux(runner=DeskFakeTmux(
            {"@claude_win": "@0", "@claude_left": "%0", "@claude_center": "%1", "@claude_right": "%2"},
            [("%0", "@0", "0", "", "", ""), ("%1", "@0", "0", "cur", "100", ""), ("%2", "@0", "0", "", "", ""),
             ("%10", "@5", "0", "old", self.hour_ago, "")]), names=get_provider("claude").tmux)
        claude = FakeAgent("claude", {"old": LiveSession(RUN_IDLE, status_since=self.NOW - 3600)})
        self.assertEqual(tl.reclaim_hidden(tmux, claude, idle_ttl=5, idle_cap=4, children=lambda: {}), ["%10"])


class TmuxBridgeIdentityTests(unittest.TestCase):
    """A conversation is found by (provider, id): the same id under another provider starts a pane of its own."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = Path(self._tmp.name) / "active.json"

    def test_switch_matches_the_pane_of_the_same_provider_only(self) -> None:
        profile = desk_cli_profile()
        panes = [
            ("%0", "@0", "0", "", "", ""), ("%1", "@0", "0", "cur", "100", "claude"), ("%2", "@0", "0", "", "", ""),
            ("%10", "@5", "0", "shared", "50", "claude"),  # parked claude conversation "shared"
        ]
        fake = DeskFakeTmux(desk_options(), panes)
        bridge = tl.TmuxBridge(tl.Tmux(runner=fake, names=desk_mod.DESK_CLI_TMUX), self.state_path, "%1", profile=profile)

        bridge.resume(conv("shared", "agy", T0), ["shared"])  # a viewer desk's switch would only show it: start its CLI
        self.assertEqual(len(fake.ran("new-window")), 1)  # agy's "shared" is not claude's pane
        self.assertEqual(read_active_state(self.state_path).provider, "agy")
        provider_stamps = [args for args in fake.ran("set-option") if args[-2:-1] == ["@desk_cli_provider"]]
        self.assertIn("agy", [args[-1] for args in provider_stamps])

        fake.calls.clear()
        bridge.switch(conv("shared", "claude", T0), "/w/one", ["shared"])
        self.assertEqual(fake.ran("new-window"), [])  # the parked claude pane is swapped in, not a new one
        # the swap and its centre option are one tmux call, so a sidebar check never sees one without the other
        swaps = [args for args in fake.calls if args[:6] == ["swap-pane", "-d", "-s", "%10", "-t", "%1"]]
        self.assertEqual(len(swaps), 1)
        self.assertEqual(swaps[0][6:], [";", "set-option", "-t", "desk-cli", "@desk_cli_center", "%10"])


class ActiveStateProviderTests(unittest.TestCase):
    def test_provider_survives_a_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "active.json"
            write_active_state(ActiveState("c1", "/w", "t", "2026-12-30T12:00:00+00:00", ("c1", "c2"), provider="agy"), path)
            self.assertEqual(read_active_state(path).provider, "agy")
            # a fresh session has no conversation yet but still names its provider
            write_active_state(ActiveState(None, "/w", "new", "", (), provider="claude"), path)
            loaded = read_active_state(path)
            self.assertIsNone(loaded.conversation_id)
            self.assertEqual(loaded.provider, "claude")

    def test_a_file_written_before_the_field_existed_reads_with_no_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "active.json"
            path.write_text(json.dumps({"conversation_id": "old", "workspace_path": "/w"}), encoding="utf-8")
            self.assertIsNone(read_active_state(path).provider)

    def test_a_record_without_a_provider_is_written_in_the_old_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "active.json"
            write_active_state(ActiveState("c1", "/w"), path)
            self.assertNotIn("provider", json.loads(path.read_text(encoding="utf-8")))


class InitialPickTests(unittest.TestCase):
    def test_the_workspace_opens_on_the_newest_conversation_of_any_provider(self) -> None:
        merged = merge_conversations([[conv("c1", "claude", T0)], [conv("a1", "agy", T0 + timedelta(minutes=1), "/w/agy")]])
        self.assertEqual(tl.initial_pick(merged, "claude"), ("a1", "/w/agy", "a1", "agy"))

    def test_with_no_conversations_a_fresh_session_of_the_default_provider_starts(self) -> None:
        conversation_id, workspace, _title, provider = tl.initial_pick([], "claude", "new")
        self.assertIsNone(conversation_id)
        self.assertEqual(provider, "claude")
        self.assertEqual(tl.initial_target([])[0], None)  # the three-value helper is unchanged


class QuotaAndLabelsTests(unittest.TestCase):
    """The desk keeps every provider's quota, and a conversation's own provider decides the figures and wording shown."""

    def setUp(self) -> None:
        self.claude_labels = get_provider("claude").labels
        self.agy_labels = get_provider("agy").labels

    def fake_provider(self, name, conversations, quota):
        provider = mock.Mock()
        provider.name = name
        provider.labels = self.claude_labels if name == "claude" else self.agy_labels
        provider.needs_discovery = name == "agy"
        provider.quota_path = Path("/nonexistent/quota.json")
        provider.list_conversations.return_value = conversations
        provider.load_quota.return_value = quota
        return provider

    def test_reload_state_holds_every_providers_quota_and_wording(self) -> None:
        claude = self.fake_provider("claude", [conv("c1", "claude", T0)],
                                    QuotaInfo("sonnet", 71.0, 40.0, T0))
        agy = self.fake_provider("agy", [conv("a1", "agy", T0 - timedelta(minutes=5))], None)
        state = ViewState(labels=self.claude_labels)
        reload_state(state, claude, providers={"claude": claude, "agy": agy})
        self.assertEqual([c.conversation_id for c in state.conversations], ["c1", "a1"])
        self.assertEqual(state.quota_for("claude")[0].five_hour_remaining_pct, 71.0)
        self.assertIsNone(state.quota_for("agy")[0])
        self.assertEqual(state.labels_for("agy").glyph, "⋂")

    def test_right_pane_figures_come_from_the_active_conversations_provider(self) -> None:
        claude = self.fake_provider("claude", [], QuotaInfo("sonnet", 71.0, 40.0, T0))
        agy = self.fake_provider("agy", [], None)
        state = ViewState(labels=self.claude_labels, desk_providers=("agy", "claude"))
        reload_state(state, claude, providers={"claude": claude, "agy": agy})
        self.assertIsNotNone(state.quota_for(conv("c1", "claude", T0).provider)[0])
        self.assertIsNone(state.quota_for(conv("a1", "agy", T0).provider)[0])


class DeskCliRenderTests(unittest.TestCase):
    def state(self, providers: tuple[str, ...] = ("agy", "claude"), provider_filter: tuple[str, ...] = ()) -> ViewState:
        labels = get_provider("claude").labels
        return ViewState(
            conversations=merge_conversations([[conv("c1", "claude", T0, title="Claude talk")],
                                               [conv("a1", "agy", T0 - timedelta(minutes=3), title="agy talk")]]),
            desk_providers=providers, provider_filter=provider_filter, new_provider="agy", labels=labels,
            provider_labels={"claude": labels, "agy": get_provider("agy").labels}, bin_name="desk-cli",
            now=T0 + timedelta(minutes=10), selected=1, workspaces=[ALL_WORKSPACES],
        )

    def test_second_line_starts_with_the_provider_glyph_and_new_row_names_its_provider(self) -> None:
        text = render_pane("left", self.state(), 40, 16)
        plain = ui_mod.strip_ansi(text)
        self.assertIn("✻", plain)
        self.assertIn("⋂", plain)
        self.assertIn("⋂ agy · in", plain)
        self.assertIn("\x1b[1;38;5;39m⋂", text)  # agy's glyph is blue, Claude's is the orange accent
        self.assertIn("38;5;173m✻", text)  # the selected row adds reverse video to the same colour

    def test_the_agents_row_shows_all_or_the_picked_glyphs_and_opens_the_dropdown(self) -> None:
        plain = ui_mod.strip_ansi(render_pane("left", self.state(), 40, 16))
        self.assertIn("Agents: All [▼]", plain)
        picked = self.state(provider_filter=("claude",))
        self.assertIn("Agents: ✻ [▼]", ui_mod.strip_ansi(render_pane("left", picked, 40, 16)))
        self.assertIn("38;5;173m✻", render_pane("left", picked, 40, 16))  # the glyph keeps its provider colour
        both = self.state(provider_filter=("agy", "claude"))  # every provider picked reads as All
        self.assertIn("Agents: All [▼]", ui_mod.strip_ansi(render_pane("left", both, 40, 16)))
        hit = ui_mod.hit_test(picked, 40, 16, 3, ui_mod.AGENTS_ROW, pane="left")
        self.assertEqual(hit.kind, "agents")

    def test_footer_names_the_filter_key_only_for_a_multi_provider_desk(self) -> None:
        self.assertIn("f Agents", render_pane("left", self.state(), 120, 16))
        single = self.state(providers=())
        self.assertNotIn("Agents", render_pane("left", single, 120, 16))

    def test_single_provider_list_keeps_the_original_rows(self) -> None:
        text = render_pane("left", self.state(providers=()), 40, 16)
        self.assertNotIn("✻", text)
        self.assertNotIn("⋂", text)
        self.assertNotIn("All", text)

    def test_f_key_opens_the_agents_dropdown_and_is_inert_for_one_provider(self) -> None:
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        app = App(interval=15.0, fd=slave)
        app.state = self.state()
        app._handle_key("f")
        self.assertTrue(app.state.dropdown_open)
        self.assertEqual(app.state.dropdown_mode, "agents")
        app._handle_key("f")  # f closes it again
        self.assertFalse(app.state.dropdown_open)
        single = App(interval=15.0, fd=slave)
        single.state = self.state(providers=())
        single._handle_key("f")
        self.assertFalse(single.state.dropdown_open)
        self.assertEqual(single.state.provider_filter, ())


class RacingAgent(FakeAgent):
    """A provider whose live-state scan runs ``race`` first, as the real scan can take a while."""

    def __init__(self, name: str, race, live: dict[str, LiveSession] | None = None, status_times: bool = True) -> None:
        super().__init__(name, live, status_times)
        self.race = race

    def live_states(self) -> dict[str, LiveSession]:
        self.race()
        return self.live


class ReclaimRaceTests(unittest.TestCase):
    """Finding 1: reclaim re-reads each pane before it kills it, so a pane taken, moved or used during the scan survives."""

    def test_a_pane_taken_moved_or_used_during_the_scan_is_not_killed(self) -> None:
        now = time.time()
        hour_ago = str(int(now - 3600))
        fake = DeskFakeTmux(desk_options(), [
            ("%0", "@0", "0", "", "", ""), ("%1", "@0", "0", "cur", "100", "claude"), ("%2", "@0", "0", "", "", ""),
            ("%10", "@5", "0", "taken", hour_ago, "claude"), ("%11", "@5", "0", "used", hour_ago, "claude"),
            ("%12", "@5", "0", "moved", hour_ago, "claude"), ("%13", "@5", "0", "idle", hour_ago, "claude"),
        ])

        def race() -> None:  # the user switches while the live states are read
            fake.options["@desk_cli_center"] = "%10"
            fake.panes = [
                ("%0", "@0", "0", "", "", ""), ("%1", "@0", "0", "cur", "100", "claude"), ("%2", "@0", "0", "", "", ""),
                ("%10", "@5", "0", "taken", hour_ago, "claude"), ("%11", "@5", "0", "used", str(int(now)), "claude"),
                ("%12", "@0", "0", "moved", hour_ago, "claude"), ("%13", "@5", "0", "idle", hour_ago, "claude"),
            ]

        tmux = tl.Tmux(runner=fake, names=desk_mod.DESK_CLI_TMUX)
        live = {name: LiveSession(RUN_IDLE, status_since=now - 3600) for name in ("taken", "used", "moved", "idle")}
        claude = RacingAgent("claude", race, live)
        doomed = tl.reclaim_hidden(tmux, claude, idle_ttl=5, idle_cap=4, children=lambda: {},
                                   providers={"claude": claude})
        self.assertEqual(doomed, ["%13"])
        self.assertEqual(fake.killed, ["%13"])


class SwitchGuardTests(unittest.TestCase):
    """Finding 2: a failed switch leaves its id in the state file; a retry must not stamp it onto a pane of another CLI."""

    def test_a_retry_does_not_relabel_a_pane_of_another_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "active.json"
            write_active_state(ActiveState("C1", "/w/one", "C1", "2026-12-30T12:00:00+00:00", (), provider="claude"), state_path)
            fake = DeskFakeTmux(desk_options(), [
                ("%0", "@0", "0", "", "", ""), ("%1", "@0", "0", "", "", "agy"), ("%2", "@0", "0", "", "", ""),
            ])  # the centre is a fresh agy session with no id yet
            bridge = tl.TmuxBridge(tl.Tmux(runner=fake, names=desk_mod.DESK_CLI_TMUX), state_path, "%1",
                                   profile=desk_cli_profile())
            with mock.patch.object(tl, "reclaim_hidden"):
                bridge.switch(conv("C1", "claude", T0), "/w/one", [])
        stamped = [args for args in fake.ran("set-option")
                   if "%1" in args and args[-2] in ("@desk_cli_conv", "@desk_cli_provider")]
        self.assertEqual(stamped, [])  # the agy pane keeps its own provider and no claude id


class BackgroundPaneOrderTests(unittest.TestCase):
    """Finding 4: a new background pane is marked set up (last_used) only after its conversation and provider are set."""

    def test_the_pane_is_marked_set_up_only_after_its_identity(self) -> None:
        profile = desk_cli_profile()
        fake = DeskFakeTmux(desk_options(), [])
        bridge = tl.TmuxBridge(tl.Tmux(runner=fake, names=desk_mod.DESK_CLI_TMUX), Path("/nonexistent/active.json"),
                               "%1", profile=profile)
        bridge._start_background_pane("abc", "/w/one", "123", profile.providers["claude"])
        writes = [args[-2] for args in fake.ran("set-option") if "%20" in args]
        self.assertEqual(writes[:3], ["@desk_cli_conv", "@desk_cli_provider", "@desk_cli_last_used"])


class MultiProviderReclaimTests(unittest.TestCase):
    """Finding 5A: a pane naming a provider the desk does not have is never a reclaim candidate on a multi-provider desk."""

    def test_a_pane_of_a_provider_the_desk_does_not_have_is_left_alone(self) -> None:
        now = time.time()
        hour_ago = str(int(now - 3600))
        fake = DeskFakeTmux(desk_options(), [
            ("%0", "@0", "0", "", "", ""), ("%1", "@0", "0", "cur", "100", "claude"), ("%2", "@0", "0", "", "", ""),
            ("%10", "@5", "0", "old-claude", hour_ago, "claude"),
            ("%11", "@5", "0", "stray", hour_ago, "codex"),  # a CLI that is no longer on PATH
        ])
        tmux = tl.Tmux(runner=fake, names=desk_mod.DESK_CLI_TMUX)
        claude = FakeAgent("claude", {"old-claude": LiveSession(RUN_IDLE, status_since=now - 3600)})
        agy = FakeAgent("agy", {}, status_times=False)
        doomed = tl.reclaim_hidden(tmux, claude, idle_ttl=5, idle_cap=0, children=lambda: {},
                                   providers={"claude": claude, "agy": agy})
        self.assertEqual(doomed, ["%10"])


class DiscoveryRaceTests(unittest.TestCase):
    """Finding 3A: a discovered id is not written back over a switch that landed while the list was read."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = Path(self._tmp.name) / "active.json"
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.slave = slave

    def app(self) -> App:
        return App(interval=15.0, fd=self.slave, mode="right", state_path=self.state_path)

    def test_a_switch_during_discovery_is_not_overwritten(self) -> None:
        write_active_state(ActiveState(None, "/w", "new", now_iso(), (), provider="agy"), self.state_path)
        app = self.app()
        switched = ActiveState("other", "/w", "other", now_iso(), (), provider="claude")

        def load(provider: object) -> list[ConversationSummary]:
            write_active_state(switched, self.state_path)  # the user switches while the list is read
            return [conv("fresh", "agy", datetime.now(timezone.utc) + timedelta(seconds=30), "/w")]

        with mock.patch.object(app_mod, "load_conversations", side_effect=load):
            app._sync_pinned(100.0)
        self.assertEqual(read_active_state(self.state_path).conversation_id, "other")
        self.assertEqual(app._active.conversation_id, "other")

    def test_without_a_switch_the_discovered_id_is_recorded(self) -> None:
        write_active_state(ActiveState(None, "/w", "new", now_iso(), (), provider="agy"), self.state_path)
        app = self.app()
        fresh = conv("fresh", "agy", datetime.now(timezone.utc) + timedelta(seconds=30), "/w")
        with mock.patch.object(app_mod, "load_conversations", return_value=[fresh]):
            app._sync_pinned(100.0)
        self.assertEqual(read_active_state(self.state_path).conversation_id, "fresh")


class LaunchedResolveTests(unittest.TestCase):
    """Finding 6: standalone discovery only looks at the launching provider's conversations."""

    def test_a_fresh_agy_session_is_matched_only_among_agy_conversations(self) -> None:
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        app = App(interval=15.0, fd=slave)
        later = datetime.now(timezone.utc) + timedelta(seconds=30)
        app._launch_state = ActiveState(None, "/w", "new", now_iso(), (), provider="agy")
        app._new_pending = True
        app._current = None
        app.state.conversations = [conv("claude-new", "claude", later, "/w"), conv("agy-new", "agy", later, "/w")]
        seen: list[list[str]] = []

        def resolve(conversations, state):
            seen.append([c.conversation_id for c in conversations])
            return None

        with mock.patch.object(app_mod, "resolve_new_conversation", side_effect=resolve):
            app._resolve_launched()
        self.assertEqual(seen, [["agy-new"]])


def write_config(config_dir: Path, text: str) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / desk_mod.CONFIG_FILE).write_text(text, encoding="utf-8")


def read_config(config_dir: Path) -> dict:
    return json.loads((config_dir / desk_mod.CONFIG_FILE).read_text(encoding="utf-8"))


class SavedDefaultTests(unittest.TestCase):
    """config.json holds ``default_provider``; the priority is --provider, then the saved default, then the first installed CLI."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config_dir = Path(tmp.name) / "desk-cli"

    def test_a_saved_default_counts_only_while_its_cli_is_installed(self) -> None:
        write_config(self.config_dir, json.dumps({"default_provider": "agy"}))
        self.assertEqual(desk_mod.read_default_provider(self.config_dir, ["agy", "claude"]), "agy")
        self.assertIsNone(desk_mod.read_default_provider(self.config_dir, ["claude"]))

    def test_a_missing_or_odd_config_reads_as_no_saved_default(self) -> None:
        self.assertIsNone(desk_mod.read_default_provider(self.config_dir, ["agy", "claude"]))
        for text in ("{not json", "[]", json.dumps({"default_provider": 3}), json.dumps({"other": "agy"})):
            write_config(self.config_dir, text)
            self.assertIsNone(desk_mod.read_default_provider(self.config_dir, ["agy", "claude"]), text)

    def test_writing_keeps_other_keys_and_moves_a_corrupt_file_aside(self) -> None:
        write_config(self.config_dir, json.dumps({"other": 1, "default_provider": "agy"}))
        self.assertIsNone(desk_mod.write_default_provider(self.config_dir, "claude"))
        self.assertEqual(read_config(self.config_dir), {"other": 1, "default_provider": "claude"})
        write_config(self.config_dir, "{broken")
        aside = desk_mod.write_default_provider(self.config_dir, "agy")
        self.assertEqual(read_config(self.config_dir), {"default_provider": "agy"})
        self.assertEqual(aside.read_text(encoding="utf-8"), "{broken")  # the unreadable copy is kept, not overwritten
        self.assertEqual(sorted(os.listdir(self.config_dir)), sorted([desk_mod.CONFIG_FILE, aside.name]))  # no temp file left

    def test_priority_is_the_argument_then_the_saved_default_then_the_first_installed(self) -> None:
        installed = ["agy", "claude"]
        self.assertEqual(desk_mod.resolve_default_provider(None, installed, self.config_dir), "agy")
        write_config(self.config_dir, json.dumps({"default_provider": "claude"}))
        self.assertEqual(desk_mod.resolve_default_provider(None, installed, self.config_dir), "claude")
        self.assertEqual(desk_mod.resolve_default_provider("agy", installed, self.config_dir), "agy")
        self.assertEqual(desk_mod.resolve_default_provider(None, ["agy"], self.config_dir), "agy")  # saved, but not installed


class DeskCliStartupDefaultTests(unittest.TestCase):
    """What ``desk-cli`` starts with, as ``main`` resolves it; the tmux launch itself is replaced by a mock."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.config_dir = Path(self.root) / "cli-agent-desk" / "desk-cli"
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.root, "XDG_CACHE_HOME": self.root})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(desk_mod.DESK_CLI_TMUX.in_tmux_env, None)

    def start(self, argv: list[str], which=which_all) -> tuple[str, desk_mod.DeskProfile]:
        """Run ``desk-cli`` with ``argv``; return the provider of this run and the profile it built."""
        launch = mock.Mock(return_value=True)
        with mock.patch.object(cli, "installed_provider_names", functools.partial(desk_mod.installed_provider_names, which=which)), \
                mock.patch.object(cli, "desk_cli_profile", functools.partial(desk_mod.desk_cli_profile, which=which)), \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True), \
                mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "launch_tmux_workspace", launch):
            self.assertEqual(cli.main(argv, desk="desk-cli"), 0)
        return launch.call_args.args[0].provider, launch.call_args.kwargs["profile"]

    def test_without_a_saved_default_the_first_installed_cli_starts_new_sessions(self) -> None:
        provider, profile = self.start([])
        self.assertEqual((provider, profile.primary.name), ("agy", "agy"))

    def test_a_saved_default_starts_new_sessions(self) -> None:
        write_config(self.config_dir, json.dumps({"default_provider": "claude"}))
        self.assertEqual(self.start([])[0], "claude")

    def test_a_saved_default_that_is_not_installed_falls_back_silently(self) -> None:
        write_config(self.config_dir, json.dumps({"default_provider": "claude"}))
        self.assertEqual(self.start([], which=which_only_agy)[0], "agy")

    def test_a_corrupt_config_falls_back_to_the_first_installed_cli(self) -> None:
        write_config(self.config_dir, "{broken")
        self.assertEqual(self.start([])[0], "agy")

    def test_provider_wins_for_this_run_and_never_writes_the_config(self) -> None:
        write_config(self.config_dir, json.dumps({"default_provider": "claude"}))
        self.assertEqual(self.start(["--provider", "agy"])[0], "agy")
        self.assertEqual(read_config(self.config_dir), {"default_provider": "claude"})
        self.assertEqual(self.start(["--provider", "claude"])[0], "claude")
        self.assertEqual(read_config(self.config_dir), {"default_provider": "claude"})


class PaneRecorderTmux:
    """Stands in for the tmux runner: ``has-session`` says no session exists yet, every other command succeeds."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        args = argv[3:]
        self.calls.append(args)
        return subprocess.CompletedProcess(argv, 1 if args[0] == "has-session" else 0, "", "")

    def ran(self, command: str) -> list[list[str]]:
        return [args for args in self.calls if args and args[0] == command]


class SidebarProviderTests(unittest.TestCase):
    """The panes are separate processes: the sidebar and the centre must name this run's provider in their own command."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.root, "XDG_CACHE_HOME": self.root})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(desk_mod.DESK_CLI_TMUX.in_tmux_env, None)

    def pane_providers(self, argv: list[str]) -> tuple[str, str]:
        """Provider named by the sidebar pane command and by the centre pane command of a fresh workspace started with ``argv``."""
        fake = PaneRecorderTmux()
        real_launch = cli.launch_tmux_workspace
        paths = ["--state-file", str(Path(self.root) / "active.json"), "--layout-file", str(Path(self.root) / "layout.json"),
                 "--workspaces-file", str(Path(self.root) / "workspaces.json")]

        def launch(args, **kwargs):
            return real_launch(args, tmux=tl.Tmux(runner=fake, names=desk_mod.DESK_CLI_TMUX), exec_fn=lambda *_: None, **kwargs)

        with mock.patch.object(cli, "installed_provider_names", functools.partial(desk_mod.installed_provider_names, which=which_all)), \
                mock.patch.object(cli, "desk_cli_profile", functools.partial(desk_mod.desk_cli_profile, which=which_all)), \
                mock.patch.object(cli, "_stdin_is_tty", return_value=True), \
                mock.patch.object(cli, "tmux_available", return_value=True), \
                mock.patch.object(cli, "launch_tmux_workspace", side_effect=launch), \
                mock.patch.object(tl, "load_conversations", return_value=[]):
            self.assertEqual(cli.main(argv + paths, desk="desk-cli"), 0)
        sidebar = shlex.split(fake.ran("respawn-pane")[0][-1])
        centre = shlex.split(next(args[-1] for args in fake.ran("split-window") if "--center-runner" in args[-1]))
        named = sidebar[sidebar.index("--provider") + 1] if "--provider" in sidebar else ""
        return named, centre[centre.index("--provider") + 1]

    def test_the_panes_name_the_provider_given_with_provider_not_the_saved_one(self) -> None:
        write_config(Path(self.root) / "cli-agent-desk" / "desk-cli", json.dumps({"default_provider": "claude"}))
        self.assertEqual(self.pane_providers(["--provider", "agy"]), ("agy", "agy"))

    def test_without_the_flag_the_centre_names_the_saved_default_and_the_sidebar_reads_it(self) -> None:
        write_config(Path(self.root) / "cli-agent-desk" / "desk-cli", json.dumps({"default_provider": "claude"}))
        self.assertEqual(self.pane_providers([]), ("", "claude"))  # the sidebar follows config.json as it changes


class NewRowSelectorRenderTests(unittest.TestCase):
    """The New row's provider selector in the narrow left pane, and which part of the row it answers to."""

    def state(self, default: str = "claude", providers: tuple[str, ...] = ("agy", "claude")) -> ViewState:
        labels = get_provider("claude").labels
        return ViewState(
            conversations=[conv("c1", "claude", T0, title="Claude talk")],
            desk_providers=providers, new_provider=default, labels=labels,
            provider_labels={"claude": labels, "agy": get_provider("agy").labels}, bin_name="desk-cli",
            now=T0 + timedelta(minutes=10), selected=0, workspaces=[ALL_WORKSPACES],
        )

    def test_the_new_row_shows_the_default_provider_as_a_selector(self) -> None:
        self.assertIn("[✻ claude ▾]", ui_mod.strip_ansi(render_pane("left", self.state("claude"), 36, 12)))
        self.assertIn("[⋂ agy ▾]", ui_mod.strip_ansi(render_pane("left", self.state("agy"), 36, 12)))

    def test_the_selector_is_clickable_and_the_rest_of_the_row_is_the_item(self) -> None:
        state = self.state()
        new_row = ui_mod._list_header_rows(state)  # the New row's first line follows the header
        self.assertEqual(ui_mod.hit_test(state, 36, 12, 34, new_row, pane="left").kind, "new_provider_cycle")
        self.assertEqual(ui_mod.hit_test(state, 36, 12, 2, new_row, pane="left"), ui_mod.Hit("item", 0))
        self.assertEqual(ui_mod.hit_test(state, 36, 12, 34, new_row + 1, pane="left"), ui_mod.Hit("item", 0))  # the meta line is not the selector

    def test_a_single_provider_desk_has_no_selector(self) -> None:
        state = self.state(providers=())
        self.assertNotIn("▾", render_pane("left", state, 36, 12))
        self.assertEqual(ui_mod.hit_test(state, 36, 12, 34, ui_mod._list_header_rows(state), pane="left"), ui_mod.Hit("item", 0))

    def test_the_footer_names_the_rotate_key_only_for_a_multi_provider_desk(self) -> None:
        self.assertIn("N Next provider", render_pane("left", self.state(), 120, 16))
        self.assertNotIn("Next provider", render_pane("left", self.state(providers=()), 120, 16))


class RecordingBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str | None, str | None]] = []

    def switch(self, item, workspace, known_ids, provider=None) -> None:
        self.calls.append((item.conversation_id if item else None, provider))

    def resume(self, item, known_ids) -> None:  # a viewer desk's double click or Enter
        self.calls.append((item.conversation_id, "resume"))


class CycleNewProviderTests(unittest.TestCase):
    """Rotating the New row's provider saves it at once; starting a session uses the provider shown."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.root, "XDG_CACHE_HOME": self.root})
        env.start()
        self.addCleanup(env.stop)
        self.config_dir = Path(self.root) / "cli-agent-desk" / "desk-cli"
        self.profile = desk_mod.desk_cli_profile(default="agy", which=which_all)  # as --provider agy would give
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.slave = slave
        self.bridge = RecordingBridge()
        size = mock.patch.object(App, "_size", return_value=(36, 20))
        size.start()
        self.addCleanup(size.stop)

    def app(self, mode: str = "standalone", profile: desk_mod.DeskProfile | None = None) -> App:
        return App(interval=15.0, fd=self.slave, mode=mode, bridge=self.bridge, profile=profile or self.profile,
                   state_path=Path(self.root) / "active.json")

    def test_n_steps_through_the_installed_providers_and_saves_each_step(self) -> None:
        app = self.app()
        self.assertEqual(app.state.new_provider, "agy")
        app._handle_key("N")
        self.assertEqual((app.state.new_provider, read_config(self.config_dir)), ("claude", {"default_provider": "claude"}))
        app._handle_key("N")
        self.assertEqual((app.state.new_provider, read_config(self.config_dir)), ("agy", {"default_provider": "agy"}))

    def test_a_saved_default_is_overridden_at_startup_and_the_first_step_saves_over_it(self) -> None:
        write_config(self.config_dir, json.dumps({"default_provider": "claude"}))
        app = self.app()  # the --provider agy run: the saved claude does not show
        self.assertEqual(app.state.new_provider, "agy")
        app._handle_key("N")
        self.assertEqual(read_config(self.config_dir), {"default_provider": "claude"})

    def test_a_click_on_the_selector_rotates_and_starts_nothing(self) -> None:
        app = self.app("left")
        new_row = ui_mod._list_header_rows(app.state) + 1  # 1-based screen row of the New row's first line
        app._handle_mouse(MouseEvent(0, 35, new_row, True))  # the selector
        self.assertEqual(app.state.new_provider, "claude")
        self.assertEqual(read_config(self.config_dir), {"default_provider": "claude"})
        self.assertEqual(self.bridge.calls, [])

    def test_enter_and_a_click_on_the_row_start_with_the_provider_shown(self) -> None:
        app = self.app("left")
        app._handle_key("N")  # now claude
        app._handle_key("\r")
        self.assertEqual(self.bridge.calls[-1], (None, "claude"))
        app._handle_mouse(MouseEvent(0, 3, ui_mod._list_header_rows(app.state) + 1, True))  # the title: a single click starts it in the sidebar
        self.assertEqual(self.bridge.calls[-1], (None, "claude"))
        self.assertEqual(len(self.bridge.calls), 2)

    def test_n_key_starts_nothing(self) -> None:
        app = self.app("left")
        app._handle_key("N")
        self.assertEqual(self.bridge.calls, [])

    def test_a_standalone_new_session_uses_the_provider_shown(self) -> None:
        with mock.patch.object(App, "_run_agy") as run_agy:
            app = self.app()
            app._handle_key("N")
            app._handle_key("\r")
        self.assertEqual(run_agy.call_args.kwargs["provider"].name, "claude")

    def test_a_rotation_that_cannot_be_saved_still_applies_for_this_run(self) -> None:
        blocker = Path(self.root) / "not-a-directory"
        blocker.write_text("x", encoding="utf-8")  # the config directory cannot be created under a file
        app = self.app(profile=replace(self.profile, config_dir=blocker))
        app._handle_key("N")
        self.assertEqual(app.state.new_provider, "claude")
        self.assertIn("for this run only", app.state.message)


class SetDefaultCommandTests(unittest.TestCase):
    """``desk-cli --set-default NAME`` validates, saves, prints and exits without starting anything."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.root, "XDG_CACHE_HOME": self.root})
        env.start()
        self.addCleanup(env.stop)
        self.config_dir = Path(self.root) / "cli-agent-desk" / "desk-cli"

    def run_cli(self, argv: list[str], which=which_all) -> tuple[object, str, str]:
        out, err = io.StringIO(), io.StringIO()
        launch = mock.Mock(return_value=True)
        with mock.patch.object(cli, "installed_provider_names", functools.partial(desk_mod.installed_provider_names, which=which)), \
                mock.patch.object(cli, "launch_tmux_workspace", launch), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code: object = cli.main(argv, desk="desk-cli")
            except SystemExit as exc:
                code = exc.code
        launch.assert_not_called()
        return code, out.getvalue(), err.getvalue()

    def test_set_default_saves_the_name_keeps_other_keys_and_exits(self) -> None:
        write_config(self.config_dir, json.dumps({"other": 1}))
        code, out, _err = self.run_cli(["--set-default", "claude"])
        self.assertEqual(code, 0)
        self.assertIn("default provider set to claude", out)
        self.assertEqual(read_config(self.config_dir), {"other": 1, "default_provider": "claude"})

    def test_set_default_is_rejected_on_a_desk_with_one_installed_cli(self) -> None:
        code, _out, err = self.run_cli(["--set-default", "agy"], which=which_only_agy)
        self.assertEqual(code, 2)
        self.assertIn("only agy is installed", err)
        self.assertFalse(self.config_dir.exists())

    def test_set_default_rejects_an_unknown_name(self) -> None:
        code, _out, err = self.run_cli(["--set-default", "codex"])
        self.assertEqual(code, 2)
        self.assertIn("invalid choice", err)
        self.assertFalse(self.config_dir.exists())

    def test_desk_agy_has_no_set_default_flag(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            cli.main(["--set-default", "claude"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("unrecognized arguments", err.getvalue())


class StampingFakeTmux(DeskFakeTmux):
    """DeskFakeTmux that also applies ``set-option -p`` of the conversation and provider options to the pane rows."""

    COLUMNS = {"conv": 3, "provider": 5}  # pane row cells the options map to

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        args = argv[3:]
        if args[:1] == ["set-option"] and "-p" in args and "-u" not in args:
            pane, name, value = args[args.index("-t") + 1], args[-2], args[-1]
            column = self.COLUMNS.get(name.rsplit("_", 1)[-1])
            if column is not None:
                self.panes = [tuple(value if i == column else cell for i, cell in enumerate(row)) if row[0] == pane else row
                              for row in self.panes]
        return super().__call__(argv)


class PinTmuxTests(unittest.TestCase):
    """The pane side of a pin: whether a conversation has a live pane in this desk, and a centre pane that takes its id."""

    def tmux(self, panes: list[tuple[str, ...]]) -> tuple[tl.Tmux, StampingFakeTmux]:
        fake = StampingFakeTmux(desk_options(), panes)
        return tl.Tmux(runner=fake, names=desk_mod.DESK_CLI_TMUX), fake

    def test_a_live_pane_of_this_desk_holds_its_conversation_centre_or_hidden(self) -> None:
        tmux, _ = self.tmux([("%1", "@0", "0", "cur", "100", "claude"), ("%11", "@5", "0", "parked", "100", "claude"),
                             ("%12", "@5", "1", "gone", "100", "claude")])
        self.assertTrue(tl.conv_has_pane(tmux, "cur", "claude"))
        self.assertTrue(tl.conv_has_pane(tmux, "parked", "claude"))
        self.assertFalse(tl.conv_has_pane(tmux, "gone", "claude"))  # its pane is dead
        self.assertFalse(tl.conv_has_pane(tmux, "never-opened", "claude"))  # running in another desk, or not at all

    def test_a_pane_of_another_provider_with_the_same_id_is_not_this_conversation(self) -> None:
        tmux, _ = self.tmux([("%11", "@5", "0", "same", "100", "agy")])
        self.assertFalse(tl.conv_has_pane(tmux, "same", "claude"))

    def test_a_pane_without_a_provider_option_counts_for_any_provider(self) -> None:
        tmux, _ = self.tmux([("%11", "@5", "0", "legacy", "100", "")])
        self.assertTrue(tl.conv_has_pane(tmux, "legacy", "claude"))

    def test_a_centre_pane_without_an_id_takes_the_pinned_conversation(self) -> None:
        tmux, fake = self.tmux([("%1", "@0", "0", "", "100", "")])  # a new agy session, id not stamped yet
        tl.stamp_centre_pane(tmux, "new-agy", "agy")
        self.assertEqual(fake.ran("set-option"), [
            ["set-option", "-p", "-t", "%1", "@desk_cli_conv", "new-agy"],
            ["set-option", "-p", "-t", "%1", "@desk_cli_provider", "agy"],
        ])
        self.assertTrue(tl.conv_has_pane(tmux, "new-agy", "agy"))

    def test_a_centre_pane_that_already_has_an_id_is_left_alone(self) -> None:
        tmux, fake = self.tmux([("%1", "@0", "0", "cur", "100", "claude")])
        tl.stamp_centre_pane(tmux, "other", "claude")
        self.assertEqual(fake.ran("set-option"), [])

    def test_a_centre_pane_of_another_provider_is_left_alone(self) -> None:
        tmux, fake = self.tmux([("%1", "@0", "0", "", "100", "claude")])
        tl.stamp_centre_pane(tmux, "new-agy", "agy")  # a claude pane never takes an agy id
        self.assertEqual(fake.ran("set-option"), [])


class PinAppTests(unittest.TestCase):
    """In the desk-cli sidebar a click on a marker, or P, pins a live conversation in the shared pins file. It never opens it."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.root, "XDG_CACHE_HOME": self.root})
        env.start()
        self.addCleanup(env.stop)
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.slave = slave
        self.bridge = RecordingBridge()
        size = mock.patch.object(App, "_size", return_value=(40, 30))
        size.start()
        self.addCleanup(size.stop)
        self.fake = StampingFakeTmux(desk_options(), [])
        self.tmux = tl.Tmux(runner=self.fake, names=desk_mod.DESK_CLI_TMUX)

    def pinned(self) -> frozenset:
        """What the shared pins file holds now, as (provider, conversation id) pairs."""
        return pins_mod.load_pins(pins_mod.pins_path())

    def app(self, profile: desk_mod.DeskProfile | None = None) -> App:
        app = App(interval=15.0, fd=self.slave, mode="left", bridge=self.bridge, tmux=self.tmux,
                  profile=profile or desk_cli_profile(default="claude"), state_path=Path(self.root) / "active.json")
        app.state.conversations = [replace(conv("c1", "claude", T0, title="Claude talk"), is_alive=True),
                                   conv("g1", "agy", T0 - timedelta(hours=1), title="Agy talk")]
        return app

    def title_y(self, app: App, title: str) -> int:
        """Screen row of a conversation's title line in the sidebar, under the list header."""
        target = next(each for each in app.state.conversations if each.title == title)
        return ui_mod._list_header_rows(app.state) + 2 * ui_mod.visible_items(app.state).index(target)

    def select(self, app: App, title: str) -> None:
        app.state.selected = ui_mod.visible_items(app.state).index(next(each for each in app.state.conversations if each.title == title))

    def test_a_click_on_the_marker_pins_without_opening_or_selecting_the_conversation(self) -> None:
        self.fake.panes = [("%11", "@5", "0", "c1", "100", "claude")]
        app = self.app()
        app.state.selected = 0  # the New row
        app._handle_mouse(MouseEvent(0, 1, self.title_y(app, "Claude talk") + 1, True))
        self.assertEqual(self.pinned(), frozenset({("claude", "c1")}))
        self.assertEqual(self.bridge.calls, [])
        self.assertEqual(app.state.selected, 0)
        self.assertEqual(app.state.message, "pinned: Claude talk")

    def test_p_pins_the_selected_conversation_and_p_again_unpins_it(self) -> None:
        self.fake.panes = [("%11", "@5", "0", "c1", "100", "claude")]
        app = self.app()
        self.select(app, "Claude talk")
        app._handle_key("P")
        self.assertEqual(self.pinned(), frozenset({("claude", "c1")}))
        app._handle_key("P")
        self.assertEqual(app.state.message, "unpinned: Claude talk")
        self.assertEqual(self.pinned(), frozenset())
        self.assertEqual(self.bridge.calls, [])

    def test_a_live_conversation_running_outside_this_desk_is_pinned_with_a_short_notice(self) -> None:
        app = self.app()  # no pane of c1 in this desk
        app._handle_mouse(MouseEvent(0, 1, self.title_y(app, "Claude talk") + 1, True))
        self.assertEqual(self.pinned(), frozenset({("claude", "c1")}))
        self.assertEqual(app.state.message, "pinned: running outside desk-cli")
        self.assertLessEqual(len(app.state.message), 36)  # fits a 36-column pane

    def test_a_closed_conversation_cannot_be_pinned(self) -> None:
        app = self.app()
        self.select(app, "Agy talk")  # closed: is_alive is False
        app._handle_key("P")
        self.assertEqual(app.state.message, "closed: open it to pin")
        self.assertEqual(self.pinned(), frozenset())

    def test_a_pinned_conversation_that_has_closed_can_still_be_unpinned(self) -> None:
        pins_mod.flip_pin(pins_mod.pins_path(), "agy", "g1")
        app = self.app()
        self.select(app, "Agy talk")
        app._handle_key("P")
        self.assertEqual(app.state.message, "unpinned: Agy talk")
        self.assertEqual(self.pinned(), frozenset())

    def test_a_click_on_the_title_selects_and_a_double_click_resumes(self) -> None:
        # desk-cli is a viewer desk: the first click shows the conversation, a double click resumes it
        self.fake.panes = [("%11", "@5", "0", "c1", "100", "claude")]
        app = self.app()
        y = self.title_y(app, "Claude talk")
        app._handle_mouse(MouseEvent(0, 3, y + 1, True))
        self.assertEqual(self.bridge.calls, [])  # a quick second click resumes without showing first
        self.assertEqual(app.state.selected, ui_mod.visible_items(app.state).index(app.state.conversations[0]))
        app._handle_mouse(MouseEvent(0, 3, y + 1, True))
        self.assertEqual(self.bridge.calls[-1], ("c1", "resume"))
        self.assertEqual(self.pinned(), frozenset())

    def test_a_pin_made_while_the_setting_says_running_names_this_desks_server(self) -> None:
        self.fake.panes = [("%11", "@5", "0", "c1", "100", "claude")]
        profile = desk_cli_profile(default="claude")
        desk_mod.write_config(profile.config_dir, {"pin_lifetime": "running"})
        app = self.app(profile)
        self.select(app, "Claude talk")
        with mock.patch.object(pins_mod, "server_started", return_value=4321) as probe:  # the desk's server is up
            app._handle_key("P")
            probe.assert_called_with(self.tmux.socket)
            record = json.loads(pins_mod.pins_path().read_text(encoding="utf-8"))["pins"][0]
            self.assertEqual(record, {"provider": "claude", "conversation_id": "c1",
                                      "tmux_socket": self.tmux.socket, "tmux_started": 4321})
            self.assertEqual(self.pinned(), frozenset({("claude", "c1")}))

    def test_a_pin_made_with_the_default_setting_lasts_and_names_no_server(self) -> None:
        self.fake.panes = [("%11", "@5", "0", "c1", "100", "claude")]
        app = self.app()
        self.select(app, "Claude talk")
        with mock.patch.object(pins_mod, "server_started") as probe:
            app._handle_key("P")
        probe.assert_not_called()
        self.assertEqual(json.loads(pins_mod.pins_path().read_text(encoding="utf-8"))["pins"],
                         [{"provider": "claude", "conversation_id": "c1"}])

    def test_a_pin_file_that_cannot_be_written_is_reported_not_raised(self) -> None:
        app = self.app()
        self.select(app, "Claude talk")
        with mock.patch.object(app_mod, "flip_pin", side_effect=OSError("disk full")):
            app._handle_key("P")
        self.assertEqual(app.state.message, "pin failed: disk full")

    def test_a_tmux_failure_while_checking_panes_still_pins_and_says_it_runs_outside(self) -> None:
        app = self.app()
        self.select(app, "Claude talk")
        with mock.patch.object(app_mod, "conv_has_pane", side_effect=tl.TmuxError("no server")):
            app._handle_key("P")
        self.assertEqual(self.pinned(), frozenset({("claude", "c1")}))
        self.assertEqual(app.state.message, "pinned: running outside desk-cli")

    def test_a_corrupt_pins_file_is_kept_aside_and_the_user_is_told(self) -> None:
        path = pins_mod.pins_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        self.fake.panes = [("%11", "@5", "0", "c1", "100", "claude")]
        app = self.app()
        self.select(app, "Claude talk")
        app._handle_key("P")
        self.assertEqual(app.state.message, "corrupt pins.json moved aside")
        self.assertEqual(self.pinned(), frozenset({("claude", "c1")}))
        kept = list(path.parent.glob("pins.json.corrupt-*"))
        self.assertEqual([p.read_text(encoding="utf-8") for p in kept], ["{broken"])

    def test_the_new_row_marker_still_starts_a_session(self) -> None:
        app = self.app()
        app._handle_mouse(MouseEvent(0, 1, ui_mod._list_header_rows(app.state) + 1, True))  # the New row's title line
        self.assertEqual(self.bridge.calls[-1][0], None)
        self.assertEqual(self.pinned(), frozenset())

    def test_p_with_nothing_selected_says_so(self) -> None:
        app = self.app()
        app.state.conversations = []
        app._handle_key("P")
        self.assertEqual(app.state.message, "Nothing to pin: select a conversation")
        self.assertEqual(self.pinned(), frozenset())

    def test_a_new_agy_conversation_in_the_centre_is_stamped_when_pinned(self) -> None:
        # The centre pane has no id yet: the agy session was started and its id is only known to the active state.
        self.fake.panes = [("%1", "@0", "0", "", "100", "")]
        write_active_state(ActiveState(conversation_id="g1", workspace_path="/w/one", title="Agy talk", launched_at=now_iso(),
                                       known_ids=(), provider="agy"), Path(self.root) / "active.json")
        app = self.app()
        app.state.conversations[1] = replace(app.state.conversations[1], is_alive=True)
        self.select(app, "Agy talk")
        app._handle_key("P")
        self.assertEqual(self.pinned(), frozenset({("agy", "g1")}))
        self.assertEqual(app.state.message, "pinned: Agy talk")  # the centre pane now carries the id, so it is in this desk
        self.assertEqual(self.fake.panes[0][3:6], ("g1", "100", "agy"))

    def test_pins_are_read_back_on_load_and_after_a_restart(self) -> None:
        pins_mod.flip_pin(pins_mod.pins_path(), "claude", "c1")
        app = self.app()
        app._reload_pins()
        self.assertEqual(app.state.pinned_keys, frozenset({("claude", "c1")}))
        self.assertIn("\x1b[31m● \x1b[0mClaude talk", ui_mod.render_pane("left", app.state, 40, 30))
        restarted = self.app()  # a new sidebar process reads the same file
        restarted._reload_pins()
        self.assertEqual(restarted.state.pinned_keys, frozenset({("claude", "c1")}))

    def test_a_single_provider_desk_pins_from_its_marker_and_from_p_like_desk_cli(self) -> None:
        self.fake.panes = [("%11", "@5", "0", "c1", "100", "claude")]
        app = self.app(profile=desk_mod.single_desk(get_provider("claude")))
        self.assertTrue(app.state.pinning)
        app._handle_mouse(MouseEvent(0, 1, self.title_y(app, "Claude talk") + 1, True))
        self.assertEqual(self.pinned(), frozenset({("claude", "c1")}))
        self.assertEqual(self.bridge.calls, [])
        self.select(app, "Claude talk")
        app._handle_key("P")
        self.assertEqual(app.state.message, "unpinned: Claude talk")
        self.assertEqual(self.pinned(), frozenset())


if __name__ == "__main__":
    unittest.main()
