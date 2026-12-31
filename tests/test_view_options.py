"""The Agents dropdown (multi-provider filter), the workspace dropdown's full-path option, and the disambiguated
workspace labels. Config files live in a temporary directory, so nothing touches the user's config.json."""

from __future__ import annotations

import json
import os
import pty
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import desk as desk_mod  # noqa: E402
from cli_agent_desk import ui as ui_mod  # noqa: E402
from cli_agent_desk.app import App  # noqa: E402
from cli_agent_desk.data import ALL_WORKSPACES, workspace_labels  # noqa: E402
from cli_agent_desk.keys import MouseEvent  # noqa: E402
from cli_agent_desk.providers import get_provider  # noqa: E402
from cli_agent_desk.ui import BUTTON_ROW, AGENTS_ROW, Hit, ViewState, compute_geometry, hit_test, render_pane, render_screen, selected_providers, strip_ansi  # noqa: E402
from helpers import conv, skip_state_migration  # noqa: E402

setUpModule = skip_state_migration

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
COLS, ROWS = 120, 35


def which_all(command: str) -> str | None:
    return f"/usr/bin/{command}"


class LabelTests(unittest.TestCase):
    def test_unique_names_stay_plain_and_all_has_no_label(self) -> None:
        self.assertEqual(workspace_labels([ALL_WORKSPACES, "/w/one", "/w/two"]), {"/w/one": "one", "/w/two": "two"})

    def test_a_shared_name_gets_its_parent_folder(self) -> None:
        labels = workspace_labels(["/home/u/work/app", "/home/u/play/app", "/home/u/other"])
        self.assertEqual(labels["/home/u/work/app"], "app (work)")
        self.assertEqual(labels["/home/u/play/app"], "app (play)")
        self.assertEqual(labels["/home/u/other"], "other")

    def test_parents_are_added_until_the_labels_differ(self) -> None:
        labels = workspace_labels(["/a/x/app", "/b/x/app"])
        self.assertEqual(labels, {"/a/x/app": "app (a/x)", "/b/x/app": "app (b/x)"})

    def test_a_root_level_folder_is_labelled_with_the_root(self) -> None:
        labels = workspace_labels(["/app", "/x/app"])
        self.assertEqual(labels, {"/app": "app (/)", "/x/app": "app (x)"})

    def test_the_view_state_labels_clashing_workspaces_in_the_button_and_dropdown(self) -> None:
        state = ViewState(workspaces=[ALL_WORKSPACES, "/a/app", "/b/app"], workspace_index=1, dropdown_open=True)
        self.assertIn("Workspace: app (a) [▼]", strip_ansi(render_pane("left", state, 32, 24)))
        plain = strip_ansi(render_pane("left", state, 32, 24))  # tall enough for the box: it stops at half the pane
        self.assertIn("app (a)", plain)
        self.assertIn("app (b)", plain)


class SelectionTests(unittest.TestCase):
    def test_nothing_or_everything_picked_means_every_provider(self) -> None:
        providers = ("agy", "claude")
        self.assertEqual(selected_providers(ViewState(desk_providers=providers)), ())
        self.assertEqual(selected_providers(ViewState(desk_providers=providers, provider_filter=("agy", "claude"))), ())
        self.assertEqual(selected_providers(ViewState(desk_providers=providers, provider_filter=("claude",))), ("claude",))

    def test_picks_come_back_in_the_desks_order_and_unknown_names_are_ignored(self) -> None:
        state = ViewState(desk_providers=("agy", "claude", "codex"), provider_filter=("codex", "agy", "gone"))
        self.assertEqual(selected_providers(state), ("agy", "codex"))

    def test_a_single_provider_desk_never_filters(self) -> None:
        self.assertEqual(selected_providers(ViewState(provider_filter=("claude",))), ())

    def test_saved_names_that_are_not_installed_are_dropped_on_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)
            (config / desk_mod.CONFIG_FILE).write_text(json.dumps({"provider_filter": ["claude", "gone", 3]}), encoding="utf-8")
            self.assertEqual(desk_mod.read_provider_filter(config, ("agy", "claude")), ("claude",))
            self.assertEqual(desk_mod.read_provider_filter(config, ("agy",)), ())
            (config / desk_mod.CONFIG_FILE).write_text(json.dumps({"provider_filter": "claude"}), encoding="utf-8")
            self.assertEqual(desk_mod.read_provider_filter(config, ("agy", "claude")), ())

    def test_show_full_path_reads_only_a_real_boolean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)
            (config / desk_mod.CONFIG_FILE).write_text(json.dumps({"show_full_path": True}), encoding="utf-8")
            self.assertIs(desk_mod.read_settings(config).show_full_path, True)
            (config / desk_mod.CONFIG_FILE).write_text(json.dumps({"show_full_path": "yes"}), encoding="utf-8")
            self.assertIsNone(desk_mod.read_settings(config).show_full_path)


def multi_state(**overrides) -> ViewState:
    base = dict(
        desk_providers=("agy", "claude"), labels=get_provider("claude").labels,
        provider_labels={"claude": get_provider("claude").labels, "agy": get_provider("agy").labels},
        workspaces=[ALL_WORKSPACES, "/w/one", "/w/two"], now=NOW, new_provider="claude",
    )
    base.update(overrides)
    return ViewState(**base)


class AgentsDropdownRenderTests(unittest.TestCase):
    def test_the_dropdown_has_one_checkbox_per_provider_under_the_agents_row(self) -> None:
        state = multi_state(dropdown_open=True, dropdown_mode="agents", provider_filter=("claude",))
        plain = strip_ansi(render_screen(state, COLS, ROWS))
        self.assertIn("[ ] ⋂ agy", plain)  # agy's glyph is ⋂
        self.assertIn("[x] ✻ claude", plain)
        self.assertIn("Enter/Space Toggle", plain)
        lines = render_pane("left", state, 32, 12).split("\n")
        self.assertIn("Agents:", strip_ansi(lines[AGENTS_ROW]))

    def test_the_agents_row_hit_tests_and_the_checkbox_rows_map_to_providers(self) -> None:
        state = multi_state(dropdown_open=True, dropdown_mode="agents")
        render_pane("left", state, 32, 12)
        self.assertEqual(hit_test(state, 32, 12, 2, AGENTS_ROW, pane="left"), Hit("agents"))
        self.assertEqual(hit_test(state, 32, 12, 2, AGENTS_ROW + 2, pane="left"), Hit("dropdown", 0))  # agy
        self.assertEqual(hit_test(state, 32, 12, 2, AGENTS_ROW + 3, pane="left"), Hit("dropdown", 1))  # claude
        self.assertEqual(hit_test(state, 32, 12, 2, AGENTS_ROW + 4, pane="left").kind, "dropdown_edge")

    def test_the_workspace_button_stays_plain_while_the_agents_dropdown_is_open(self) -> None:
        state = multi_state(dropdown_open=True, dropdown_mode="agents")
        frame = render_pane("left", state, 32, 12).split("\n")
        self.assertNotIn("\x1b[7", frame[BUTTON_ROW])


class FullPathRenderTests(unittest.TestCase):
    def test_each_workspace_gets_a_gray_full_path_line_when_the_option_is_on(self) -> None:
        state = multi_state(workspaces=[ALL_WORKSPACES, "/home/u/work/app", "/home/u/play/app"], show_full_path=True,
                            dropdown_open=True)
        plain = strip_ansi(render_pane("left", state, 40, 20))
        self.assertIn("  /home/u/work/app", plain)
        self.assertIn("  /home/u/play/app", plain)
        self.assertIn("[x] Show full path", plain)
        off = strip_ansi(render_pane("left", replace(state, show_full_path=False), 40, 20))
        self.assertNotIn("/home/u/work/app", off)  # the path is only on the dropdown when asked for

    def test_a_long_path_keeps_its_end_and_loses_its_front(self) -> None:
        state = multi_state(workspaces=[ALL_WORKSPACES, "/home/u/Project/long-folder-name"], show_full_path=True,
                            dropdown_open=True)
        plain = strip_ansi(render_pane("left", state, 24, 14))
        self.assertIn("…", plain)  # the front is cut ...
        self.assertIn("folder-name", plain)  # ... and the end stays

    def test_the_all_entry_has_no_path_line(self) -> None:
        state = multi_state(workspaces=[ALL_WORKSPACES], show_full_path=True, dropdown_open=True)
        render_pane("left", state, 40, 14)
        self.assertEqual(ui_mod._entry_rows(state, ui_mod.dropdown_entries(state)[0]), 1)

    def test_hit_testing_maps_both_rows_of_a_two_row_entry_to_the_same_workspace(self) -> None:
        state = multi_state(workspaces=[ALL_WORKSPACES, "/w/one", "/w/two"], show_full_path=True, dropdown_open=True)
        render_pane("left", state, 32, 30)
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 1, pane="left").kind, "dropdown_edge")  # top border
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 2, pane="left"), Hit("dropdown", 0))  # full-path toggle
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 3, pane="left"), Hit("dropdown", 1))  # ALL, one row
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 4, pane="left"), Hit("dropdown", 2))  # one: name
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 5, pane="left"), Hit("dropdown", 2))  # one: path
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 6, pane="left"), Hit("dropdown", 3))  # two: name

    def test_the_hidden_submenu_follows_the_option(self) -> None:
        state = multi_state(workspaces=[ALL_WORKSPACES], hidden_workspaces=("/w/old",), show_full_path=True,
                            dropdown_mode="hidden", dropdown_open=True)
        plain = strip_ansi(render_pane("left", state, 40, 14))
        self.assertIn("  /w/old", plain)

    def test_a_full_path_list_scrolls_by_rows_and_keeps_the_cursor_visible(self) -> None:
        many = [ALL_WORKSPACES] + [f"/w/proj{n:02d}" for n in range(20)]
        # Entries: the full-path toggle 0, ALL 1, then proj00 at 2, so proj17 is entry 19.
        state = multi_state(workspaces=many, show_full_path=True, dropdown_open=True, dropdown_cursor=19)
        frame = strip_ansi(render_screen(state, COLS, 20))
        self.assertIn("proj17", frame)
        self.assertGreater(state.dropdown_offset, 0)


class AgentsAppTests(unittest.TestCase):
    """Keyboard and mouse on the Agents dropdown of a real App, with the saved settings in a temporary config dir."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Path(self.tmp.name)
        profile = desk_mod.desk_cli_profile(default="claude", which=which_all)
        self.profile = replace(profile, config_dir=self.config)
        self.app = self.make_app(self.profile)
        self.app.state = multi_state(conversations=[], workspaces=[ALL_WORKSPACES])
        self.app.state.provider_filter = ()
        size = mock.patch.object(App, "_size", return_value=(COLS, ROWS))
        size.start()
        self.addCleanup(size.stop)

    def make_app(self, profile) -> App:
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        return App(interval=15.0, fd=slave, profile=profile)

    def saved(self) -> dict:
        return json.loads((self.config / desk_mod.CONFIG_FILE).read_text(encoding="utf-8"))

    def test_f_opens_the_dropdown_space_toggles_and_it_stays_open(self) -> None:
        app = self.app
        app._handle_key("f")
        self.assertEqual((app.state.dropdown_open, app.state.dropdown_mode), (True, "agents"))
        app._handle_key(" ")  # the first row is agy
        self.assertEqual(app.state.provider_filter, ("agy",))
        self.assertTrue(app.state.dropdown_open)
        app._handle_key("down")
        app._handle_key("\r")  # claude: now both are picked, which is All
        self.assertEqual(app.state.provider_filter, ("agy", "claude"))
        self.assertEqual(selected_providers(app.state), ())
        self.assertEqual(self.saved()["provider_filter"], ["agy", "claude"])
        app._handle_key("esc")
        self.assertFalse(app.state.dropdown_open)

    def test_unchecking_the_last_box_shows_every_provider_again(self) -> None:
        app = self.app
        app._handle_key("f")
        app._handle_key(" ")
        app._handle_key(" ")
        self.assertEqual(app.state.provider_filter, ())
        self.assertEqual(self.saved()["provider_filter"], [])

    def test_clicks_toggle_and_an_outside_click_closes(self) -> None:
        app = self.app
        app.state.conversations = []
        render_screen(app.state, COLS, ROWS)
        # Standalone: the body starts on screen row 1 and terminal rows count from 1, so a body row is 2 + its row.
        app._handle_mouse(MouseEvent(0, 3, 2 + AGENTS_ROW, True))  # the Agents row
        self.assertEqual((app.state.dropdown_open, app.state.dropdown_mode), (True, "agents"))
        app._handle_mouse(MouseEvent(0, 3, 2 + AGENTS_ROW + 3, True))  # claude's checkbox: the second box row
        self.assertEqual(app.state.provider_filter, ("claude",))
        self.assertTrue(app.state.dropdown_open)
        app._handle_mouse(MouseEvent(0, 60, 12, True))  # the centre pane: outside the dropdown
        self.assertFalse(app.state.dropdown_open)

    def test_the_choice_is_saved_and_a_new_run_reads_it_back(self) -> None:
        self.app._handle_key("f")
        self.app._handle_key(" ")  # agy
        self.app._handle_key("esc")
        again = self.make_app(self.profile)
        self.assertEqual(again.state.provider_filter, ("agy",))

    def test_saved_names_of_uninstalled_providers_are_ignored_at_start(self) -> None:
        (self.config / desk_mod.CONFIG_FILE).write_text(json.dumps({"provider_filter": ["codex"]}), encoding="utf-8")
        self.assertEqual(self.make_app(self.profile).state.provider_filter, ())

    def test_the_full_path_option_toggles_keeps_the_dropdown_open_and_is_saved(self) -> None:
        app = self.app
        app._handle_key("w")
        self.assertEqual(app.state.dropdown_mode, "list")
        self.assertEqual(app.state.dropdown_cursor, 1)  # opens on the current workspace (ALL), not on the toggle
        app.state.dropdown_cursor = 0  # the full-path toggle is the first row
        app._handle_key("\r")
        self.assertTrue(app.state.show_full_path)
        self.assertTrue(app.state.dropdown_open)
        self.assertIs(self.saved()["show_full_path"], True)
        again = self.make_app(self.profile)
        self.assertTrue(again.state.show_full_path)

    def test_the_full_path_option_keeps_the_other_saved_keys(self) -> None:
        (self.config / desk_mod.CONFIG_FILE).write_text(json.dumps({"default_provider": "agy"}), encoding="utf-8")
        app = self.make_app(self.profile)
        app._handle_key("w")
        app.state.dropdown_cursor = 0  # the full-path toggle
        app._handle_key("\r")
        self.assertEqual(self.saved(), {"default_provider": "agy", "show_full_path": True})

    def test_a_single_provider_desk_gets_the_full_path_option_too(self) -> None:
        single_profile = replace(desk_mod.single_desk(get_provider("claude")), config_dir=self.config)
        app = self.make_app(single_profile)
        app.state.workspaces = [ALL_WORKSPACES, "/w/one"]
        app._handle_key("w")
        app.state.dropdown_cursor = 0  # the full-path toggle
        app._handle_key("\r")
        self.assertTrue(app.state.show_full_path)
        self.assertIs(self.saved()["show_full_path"], True)
        app._handle_key("esc")
        app._handle_key("f")  # no Agents dropdown on a single-provider desk
        self.assertFalse(app.state.dropdown_open)


class InlineSelectorRenderTests(unittest.TestCase):
    """The selector boxes open inline: the header grows, the conversation list stays below, and one plan serves drawing and hits."""

    def lines(self, state: ViewState, rows: int) -> list[str]:
        return strip_ansi(render_pane("left", state, 32, rows)).split("\n")

    def test_the_workspace_box_pushes_the_agents_row_and_the_list_down(self) -> None:
        lines = self.lines(multi_state(dropdown_open=True, dropdown_mode="list"), 30)
        self.assertIn("Workspace:", lines[1])
        self.assertIn("┌", lines[2])
        self.assertIn("[ ] Show full path", lines[3])  # the toggle is the first row of the box
        self.assertIn("└", lines[8])
        self.assertIn("Agents:", lines[9])
        self.assertIn("─", lines[10])  # the rule
        self.assertIn("New Conversation", lines[11])

    def test_the_agents_box_hangs_from_the_agents_row_and_the_list_goes_on_below(self) -> None:
        lines = self.lines(multi_state(dropdown_open=True, dropdown_mode="agents", provider_filter=("claude",)), 30)
        self.assertIn("Workspace:", lines[1])
        self.assertIn("Agents:", lines[2])
        self.assertIn("┌", lines[3])
        self.assertIn("[ ] ⋂ agy", lines[4])
        self.assertIn("[x] ✻ claude", lines[5])
        self.assertIn("└", lines[6])
        self.assertIn("─", lines[7])
        self.assertIn("New Conversation", lines[8])

    def test_a_box_takes_at_most_half_the_pane_and_the_list_stays_visible(self) -> None:
        many = [ALL_WORKSPACES] + [f"/w/proj{n:02d}" for n in range(30)]
        state = multi_state(workspaces=many, dropdown_open=True, dropdown_mode="list", show_full_path=True)
        for rows in (16, 24, 36):
            with self.subTest(rows=rows):
                body = compute_geometry(state, 32, rows, pane="left").body_h
                plan, _offset = ui_mod._header_plan(state, body)
                box = [kind for kind, _index in plan if kind in ("top", "entry", "path", "bottom")]
                self.assertLessEqual(len(box), body // 2)
                self.assertIn("New Conversation", "\n".join(self.lines(state, rows)))

    def test_a_very_short_pane_still_draws_exactly_its_rows(self) -> None:
        state = multi_state(dropdown_open=True, dropdown_mode="list")
        for rows in (1, 3, 5, 7):
            with self.subTest(rows=rows):
                self.assertEqual(len(render_pane("left", state, 32, rows).split("\n")), rows)
                hit_test(state, 32, rows, 2, 0, pane="left")  # no error

    def test_drawing_and_hit_testing_read_the_same_rows(self) -> None:
        cases = [
            multi_state(dropdown_open=True, dropdown_mode="list", show_full_path=True),
            multi_state(dropdown_open=True, dropdown_mode="agents"),
            multi_state(dropdown_open=True, dropdown_mode="hidden", hidden_workspaces=("/w/old",)),
            multi_state(dropdown_open=True, dropdown_mode="add"),
            multi_state(),
        ]
        for state in cases:
            for rows in (14, 22, 30):
                with self.subTest(mode=state.dropdown_mode, open=state.dropdown_open, rows=rows):
                    body = compute_geometry(state, 32, rows, pane="left").body_h
                    frame = self.lines(state, rows)
                    plan, _offset = ui_mod._header_plan(state, body)
                    entries = ui_mod.dropdown_entries(state)
                    for y, (kind, index) in enumerate(plan[:body]):
                        self.assertEqual(hit_test(state, 32, rows, 2, y, pane="left"), ui_mod._plan_hit((kind, index)))
                        text = frame[y]
                        if kind == "button":
                            self.assertIn("Workspace:", text)
                        elif kind == "agents":
                            self.assertIn("Agents:", text)
                        elif kind == "top":
                            self.assertIn("┌", text)
                        elif kind == "bottom":
                            self.assertIn("└", text)
                        elif kind == "rule":
                            self.assertIn("─", text)
                        elif kind == "entry":
                            self.assertIn(entries[index].label, text)
                        elif kind == "path":
                            self.assertIn(entries[index].value[-6:], text)


class InlineSelectorAppTests(unittest.TestCase):
    """The inline selectors on a real App: one open at a time, clicks on the box and the list, the wheel and the filter."""

    setUp = AgentsAppTests.setUp
    make_app = AgentsAppTests.make_app
    saved = AgentsAppTests.saved

    def conversations(self) -> None:
        self.app.state.conversations = [
            replace(conv("a1", "/w/one", title="agy chat"), provider="agy"),
            replace(conv("c1", "/w/one", title="claude chat"), provider="claude"),
        ]

    def row_of(self, hit: Hit) -> int:
        """Screen row where a click gives ``hit``, from a fresh render of the standalone screen."""
        render_screen(self.app.state, COLS, ROWS)
        for y in range(ROWS):
            if hit_test(self.app.state, COLS, ROWS, 2, y) == hit:
                return y
        raise AssertionError(f"no row gives {hit}")

    def click(self, screen_row: int) -> None:
        self.app._handle_mouse(MouseEvent(0, 3, screen_row + 1, True))

    def wheel(self, screen_row: int, up: bool) -> None:
        self.app._handle_mouse(MouseEvent(64 if up else 65, 3, screen_row + 1, True))

    def test_one_selector_is_open_at_a_time_and_each_button_switches_or_closes(self) -> None:
        app = self.app
        app._handle_key("f")
        self.click(self.row_of(Hit("button")))  # the workspace button switches to its box
        self.assertEqual((app.state.dropdown_open, app.state.dropdown_mode), (True, "list"))
        self.click(self.row_of(Hit("agents")))  # the Agents row switches back
        self.assertEqual((app.state.dropdown_open, app.state.dropdown_mode), (True, "agents"))
        self.click(self.row_of(Hit("agents")))  # its own row closes it
        self.assertFalse(app.state.dropdown_open)
        app._handle_key("w")
        self.click(self.row_of(Hit("button")))  # the button that opened the workspace box closes it
        self.assertFalse(app.state.dropdown_open)

    def test_a_click_on_a_conversation_below_the_box_closes_it_and_selects_it(self) -> None:
        self.conversations()
        app = self.app
        app._handle_key("w")
        self.click(self.row_of(Hit("item", 1)))  # the first conversation, under the box
        self.assertFalse(app.state.dropdown_open)
        self.assertEqual(app.state.selected, 1)

    def test_the_filter_shows_in_the_list_at_once_while_the_box_stays_open(self) -> None:
        self.conversations()
        app = self.app
        app._handle_key("f")
        self.assertIn("agy chat", strip_ansi(render_screen(app.state, COLS, ROWS)))
        app._handle_key("down")
        app._handle_key(" ")  # claude only
        plain = strip_ansi(render_screen(app.state, COLS, ROWS))
        self.assertIn("claude chat", plain)
        self.assertNotIn("agy chat", plain)
        self.assertTrue(app.state.dropdown_open)

    def test_the_wheel_moves_the_box_over_it_and_the_list_under_it(self) -> None:
        self.app.state.conversations = [replace(conv(f"c{n:02d}", "/w/one", title=f"chat {n:02d}"), provider="claude")
                                        for n in range(20)]
        app = self.app
        app._handle_key("w")
        render_screen(app.state, COLS, ROWS)
        cursor, offset = app.state.dropdown_cursor, app.state.list_offset
        self.wheel(self.row_of(Hit("dropdown", 2)), up=False)
        self.assertEqual(app.state.dropdown_cursor, cursor + 1)
        self.assertEqual(app.state.list_offset, offset)
        self.wheel(self.row_of(Hit("item", 3)), up=False)
        self.assertEqual(app.state.list_offset, offset + 1)
        self.assertEqual(app.state.dropdown_cursor, cursor + 1)

    def test_the_full_path_toggle_keeps_its_row_when_the_paths_appear(self) -> None:
        app = self.app
        app._handle_key("w")
        toggle = self.row_of(Hit("dropdown", 0))
        self.click(toggle)
        self.assertTrue(app.state.show_full_path)
        self.assertTrue(app.state.dropdown_open)
        self.assertEqual(self.row_of(Hit("dropdown", 0)), toggle)  # it did not move down with the rows

    def test_w_opens_on_the_current_workspace_not_on_the_toggle(self) -> None:
        app = self.app
        app.state.workspaces = [ALL_WORKSPACES, "/w/one", "/w/two"]
        app.state.workspace_index = 2
        app._handle_key("w")
        entry = ui_mod.dropdown_entries(app.state)[app.state.dropdown_cursor]
        self.assertEqual((entry.kind, entry.value), ("workspace", "/w/two"))

    def test_the_add_box_is_inline_and_the_list_stays_below_it(self) -> None:
        self.conversations()
        app = self.app
        app._handle_key("w")
        app._handle_key("a")
        plain = strip_ansi(render_screen(app.state, COLS, ROWS))
        self.assertIn("Add workspace path:", plain)
        self.assertIn("agy chat", plain)


class WorkspaceLabelAppTests(unittest.TestCase):
    def test_notices_name_a_clashing_workspace_with_its_parent(self) -> None:
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        app = App(interval=15.0, fd=slave)
        app.state = ViewState(workspaces=[ALL_WORKSPACES, "/a/app", "/b/app"])
        self.assertEqual(app._label("/a/app"), "app (a)")
        self.assertEqual(app._label("/z/other"), "other")


if __name__ == "__main__":
    unittest.main()
