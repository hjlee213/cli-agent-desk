"""The Agents dropdown (multi-provider filter), the workspace dropdown's full-path option, and the disambiguated
workspace labels. Config files live in a temporary directory, so nothing touches the user's config.json."""

from __future__ import annotations

import functools
import json
import os
import pty
import sys
import tempfile
import threading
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
from cli_agent_desk.data import ALL_WORKSPACES, discover_workspaces, workspace_labels  # noqa: E402
from cli_agent_desk.keys import MouseEvent  # noqa: E402
from cli_agent_desk.providers import get_provider  # noqa: E402
from cli_agent_desk.ui import BUTTON_ROW, AGENTS_ROW, Hit, ViewState, compute_geometry, hit_test, render_pane, render_screen, selected_providers, strip_ansi  # noqa: E402
from cli_agent_desk.ui import scroll_thumb, display_width  # noqa: E402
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

    def test_spellings_of_one_folder_terminate_and_keep_distinct_paths_apart(self) -> None:
        # A label loop that never ends froze the UI; every input must return, with the full path as the last resort.
        for paths in (["/a/app", "/a/app/"], ["/a//app", "/a/app"], ["/a/./app", "/a/app"], ["//a/app", "/a/app/"], ["./app", "/x/app"]):
            with self.subTest(paths=paths):
                result: dict[str, dict[str, str]] = {}
                worker = threading.Thread(target=lambda: result.update(labels=workspace_labels(paths)), daemon=True)
                worker.start()
                worker.join(5)
                self.assertFalse(worker.is_alive(), "workspace_labels did not return")
                self.assertEqual(set(result["labels"]), set(paths))
        result: dict[str, dict[str, str]] = {}
        worker = threading.Thread(target=lambda: result.update(labels=workspace_labels(["/a/app", "/a/app/"])), daemon=True)
        worker.start()
        worker.join(5)
        self.assertFalse(worker.is_alive(), "workspace_labels did not return")
        self.assertEqual(result["labels"], {"/a/app": "/a/app", "/a/app/": "/a/app/"})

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
        self.assertNotIn("Show full path", plain)  # the option is a settings row now, not a row of the box
        off = strip_ansi(render_pane("left", replace(state, show_full_path=False), 40, 20))
        self.assertNotIn("/home/u/work/app", off)  # the path is only on the dropdown when asked for

    def test_a_long_path_keeps_its_end_and_loses_its_front(self) -> None:
        state = multi_state(workspaces=[ALL_WORKSPACES, "/home/u/Project/long-folder-name"], show_full_path=True,
                            dropdown_open=True)
        plain = strip_ansi(render_pane("left", state, 24, 16))  # the search row takes a row of the box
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
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 2, pane="left"), Hit("dropdown_search"))  # the search row
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 3, pane="left"), Hit("dropdown", 0))  # ALL, one row
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 4, pane="left"), Hit("dropdown", 1))  # one: name
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 5, pane="left"), Hit("dropdown", 1))  # one: path
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 6, pane="left"), Hit("dropdown", 2))  # two: name

    def test_the_hidden_submenu_follows_the_option(self) -> None:
        state = multi_state(workspaces=[ALL_WORKSPACES], hidden_workspaces=("/w/old",), show_full_path=True,
                            dropdown_mode="hidden", dropdown_open=True)
        plain = strip_ansi(render_pane("left", state, 40, 14))
        self.assertIn("  /w/old", plain)

    def test_a_full_path_list_scrolls_by_rows_and_keeps_the_cursor_visible(self) -> None:
        many = [ALL_WORKSPACES] + [f"/w/proj{n:02d}" for n in range(20)]
        # Entries: ALL 0 (fixed), then proj00 at 1, so proj17 is entry 18.
        state = multi_state(workspaces=many, show_full_path=True, dropdown_open=True, dropdown_cursor=18)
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

    def test_w_opens_on_the_current_workspace_and_the_box_has_no_full_path_row(self) -> None:
        app = self.app
        app._handle_key("w")
        self.assertEqual(app.state.dropdown_mode, "list")
        self.assertEqual(app.state.dropdown_cursor, 0)  # ALL is the current workspace, and the first row
        self.assertNotIn("Show full path", strip_ansi(render_screen(app.state, COLS, ROWS)))


class InlineSelectorRenderTests(unittest.TestCase):
    """The selector boxes open inline: the header grows, the conversation list stays below, and one plan serves drawing and hits."""

    def lines(self, state: ViewState, rows: int) -> list[str]:
        return strip_ansi(render_pane("left", state, 32, rows)).split("\n")

    def test_the_workspace_box_pushes_the_agents_row_and_the_list_down(self) -> None:
        lines = self.lines(multi_state(dropdown_open=True, dropdown_mode="list"), 30)
        self.assertIn("Workspace:", lines[1])
        self.assertIn("┌", lines[2])
        self.assertIn("/ Search", lines[3])  # the search row is the top of the box, with [+ Add] at its right end
        self.assertIn("[+ Add]", lines[3])
        self.assertIn("ALL workspaces", lines[4])  # ALL stays under it, above the workspaces that scroll
        self.assertIn("└", lines[7])
        self.assertIn("Agents:", lines[8])
        self.assertIn("─", lines[9])  # the rule
        self.assertIn("New Conversation", lines[10])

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

    def test_add_opens_the_folder_browser_in_tmux_and_refreshes(self) -> None:
        app = self.app
        app._tmux = mock.Mock()
        with mock.patch.object(app_mod, "open_folder_browser") as popup, \
                mock.patch.object(app, "refresh_data") as refresh:
            app._open_add_box()
        popup.assert_called_once()
        refresh.assert_called_once()
        self.assertNotEqual(app.state.dropdown_mode, "add")

    def test_add_falls_back_to_the_path_box_when_the_popup_fails(self) -> None:
        app = self.app
        app._tmux = mock.Mock()
        with mock.patch.object(app_mod, "open_folder_browser", side_effect=OSError("no popup")):
            app._open_add_box()
        self.assertEqual(app.state.dropdown_mode, "add")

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
        app.state.workspaces = [ALL_WORKSPACES, "/w/one"]
        app._handle_key("w")
        render_screen(app.state, COLS, ROWS)
        cursor, offset = app.state.dropdown_cursor, app.state.list_offset
        self.wheel(self.row_of(Hit("dropdown", 1)), up=False)  # the /w/one row, under ALL
        self.assertEqual(app.state.dropdown_cursor, cursor)
        self.assertEqual(app.state.list_offset, offset)
        self.wheel(self.row_of(Hit("item", 3)), up=False)
        self.assertEqual(app.state.list_offset, offset + 1)
        self.assertEqual(app.state.dropdown_cursor, cursor)

    def test_the_wheel_scrolls_a_long_box_without_moving_its_highlight(self) -> None:
        app = self.app
        app.state.workspaces = [ALL_WORKSPACES, *(f"/w/d{n:02d}" for n in range(40))]
        app._handle_key("w")
        render_screen(app.state, COLS, ROWS)
        cursor, top = app.state.dropdown_cursor, app.state.dropdown_offset
        for _notch in range(3):
            self.wheel(self.row_of(Hit("dropdown", 0)), up=False)
        render_screen(app.state, COLS, ROWS)
        self.assertEqual((app.state.dropdown_cursor, app.state.dropdown_offset), (cursor, top + 3))
        app._handle_key("down")  # a key brings the view back to the highlight
        render_screen(app.state, COLS, ROWS)
        self.assertEqual(app.state.dropdown_cursor, cursor + 1)
        self.assertLessEqual(app.state.dropdown_offset, app.state.dropdown_cursor)

    def test_the_all_row_keeps_its_row_when_the_paths_appear(self) -> None:
        app = self.app
        app.state.workspaces = [ALL_WORKSPACES, "/w/one"]
        app._handle_key("w")
        all_row = self.row_of(Hit("dropdown", 0))
        app.state.show_full_path = True  # what the settings screen saves and _sync_settings applies, with the box open
        self.assertTrue(app.state.dropdown_open)
        self.assertEqual(self.row_of(Hit("dropdown", 0)), all_row)  # the fixed rows stay put while the paths appear below

    def test_w_opens_on_the_current_workspace(self) -> None:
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



def _day(day: int) -> datetime:
    return datetime(2026, 1, day, tzinfo=timezone.utc)


class WorkspaceSearchTests(unittest.TestCase):
    """The workspace box's search row of a real App: ``/`` or a click types, the list filters live, Enter picks, Esc clears then closes."""

    PATHS = [ALL_WORKSPACES, "/home/u/Project/alpha", "/home/u/Project/Beta-tools", "/srv/work/app",
             "/home/u/play/app", "/home/u/한글폴더"]

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profile = replace(desk_mod.desk_cli_profile(default="claude", which=which_all), config_dir=Path(self.tmp.name))
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.app = App(interval=15.0, fd=slave, profile=self.profile)
        self.app.state = multi_state(conversations=[], workspaces=list(self.PATHS))
        self.app.state.provider_filter = ()
        size = mock.patch.object(App, "_size", return_value=(COLS, ROWS))
        size.start()
        self.addCleanup(size.stop)

    def keys(self, *keys: str) -> None:
        for key in keys:
            self.app._handle_key(key)

    def names(self) -> list[str]:
        """The workspaces the search matches: ALL is not a match, it stays on top whatever the search is."""
        return [entry.value for entry in ui_mod.dropdown_entries(self.app.state)
                if entry.kind == "workspace" and entry.value != ALL_WORKSPACES]

    def labels(self) -> list[str]:
        return [entry.label for entry in ui_mod.dropdown_entries(self.app.state)
                if entry.kind == "workspace" and entry.value != ALL_WORKSPACES]

    def lines(self) -> list[str]:
        return strip_ansi(render_pane("left", self.app.state, 32, 30)).split("\n")

    def test_slash_types_and_filters_the_list_by_name_and_by_path(self) -> None:
        self.keys("w", "/")
        self.keys(*"BETA")  # case-insensitive
        self.assertEqual(self.names(), ["/home/u/Project/Beta-tools"])
        self.keys("\x7f", "\x7f", "\x7f", "\x7f")
        self.keys(*"srv/")  # the full path counts too
        self.assertEqual(self.names(), ["/srv/work/app"])

    def test_the_all_entry_stays_on_top_while_the_search_filters_even_with_no_match(self) -> None:
        self.keys("w", "/", "a")
        self.assertEqual(ui_mod.dropdown_entries(self.app.state)[0].value, ALL_WORKSPACES)
        self.assertIn("ALL workspaces", self.lines()[4])  # the row under the search row, not in the list that scrolls
        self.keys("\x7f")
        self.keys(*"zzz")
        self.assertEqual(self.names(), [])
        self.assertIn("ALL workspaces", self.lines()[4])

    def test_the_search_row_shows_the_text_with_a_cursor_while_typing(self) -> None:
        self.keys("w", "/", *"pr")
        self.assertIn("/ pr_", self.lines()[3])  # the top row of the box, with the [+ Add] button at its right end
        self.assertIn("[+ Add]", self.lines()[3])

    def test_labels_keep_their_disambiguation_while_the_list_is_filtered(self) -> None:
        self.keys("w", "/", *"play")
        self.assertEqual(self.labels(), ["app (play)"])
        self.keys("\x7f", "\x7f", "\x7f", "\x7f", *"app")
        self.assertEqual(self.labels(), ["app (work)", "app (play)"])  # not plain "app"

    def test_a_search_with_no_match_shows_a_line_and_keeps_the_add_button(self) -> None:
        self.keys("w", "/", *"zzz")
        self.assertEqual(self.names(), [])
        self.assertIn("no match", self.lines()[5])  # the first scrolling row
        self.assertIn("[+ Add]", self.lines()[3])
        self.keys("\r")  # nothing to pick: ALL is not a match, so Enter does not take it
        self.assertTrue(self.app.state.dropdown_open)
        self.assertEqual(self.app.state.workspace, ALL_WORKSPACES)

    def test_enter_picks_the_highlighted_match_and_closes_the_box_and_resets_the_search(self) -> None:
        self.keys("w", "/", *"beta", "\r")
        self.assertEqual(self.app.state.workspace, "/home/u/Project/Beta-tools")
        self.assertFalse(self.app.state.dropdown_open)
        self.assertEqual((self.app.state.workspace_query, self.app.state.workspace_search), ("", False))

    def test_the_arrows_move_the_highlight_through_the_matches_while_typing(self) -> None:
        self.keys("w", "/", "a")  # several matches
        first = self.names()
        self.keys("down", "\r")
        self.assertEqual(self.app.state.workspace, first[1])

    def test_esc_clears_the_text_first_and_a_second_esc_closes_the_box(self) -> None:
        self.keys("w", "/", *"beta", "esc")
        self.assertEqual(self.app.state.workspace_query, "")
        self.assertFalse(self.app.state.workspace_search)  # the keys are the box's again: h, d, a act on the highlight
        self.assertTrue(self.app.state.dropdown_open)
        self.keys("esc")
        self.assertFalse(self.app.state.dropdown_open)

    def test_closing_the_box_resets_the_search(self) -> None:
        self.keys("w", "/", *"beta", "esc", "esc", "w")
        self.assertEqual((self.app.state.workspace_query, self.app.state.workspace_search), ("", False))
        self.assertEqual(self.names(), self.PATHS[1:])  # every workspace again, ALL on top as always

    def test_a_click_on_the_search_row_starts_typing(self) -> None:
        self.keys("w")
        render_pane("left", self.app.state, 32, 30)
        body_h = compute_geometry(self.app.state, 32, 30, pane="left").body_h
        row = ui_mod._header_plan(self.app.state, body_h)[0].index(("search", -1))
        self.app._handle_mouse(MouseEvent(0, 3, 2 + row, True))  # the terminal counts from 1, the body starts on row 1
        self.assertTrue(self.app.state.workspace_search)
        self.keys("x")
        self.assertEqual(self.app.state.workspace_query, "x")

    def test_korean_text_filters_like_the_conversation_filter(self) -> None:
        self.keys("w", "/", "한", "글")
        self.assertEqual(self.names(), ["/home/u/한글폴더"])

    def test_the_search_row_stays_put_while_the_workspaces_scroll(self) -> None:
        self.app.state.workspaces = [ALL_WORKSPACES] + [f"/w/proj{n:02d}" for n in range(30)]
        self.keys("w")
        before = self.lines()
        self.app.state.dropdown_cursor = len(ui_mod.dropdown_entries(self.app.state)) - 1
        after = self.lines()
        self.assertIn("Search", before[3])
        self.assertIn("Search", after[3])  # the same row: the search row is fixed at the top of the box
        self.assertIn("ALL workspaces", after[4])  # and so is ALL, under it
        self.assertIn("proj29", "\n".join(after))  # the list scrolled to the last workspace
        self.assertNotIn("proj29", "\n".join(before))


class WorkspaceScrollbarTests(unittest.TestCase):
    """The selector's scrollbar: a column at the box's right edge on its scrolling rows, drawn only while the rows overflow."""

    BAR = ("█", "░")

    def state(self, **overrides) -> ViewState:
        base = dict(workspaces=[ALL_WORKSPACES] + [f"/w/proj{n:02d}" for n in range(30)], dropdown_open=True, dropdown_mode="list")
        base.update(overrides)
        return multi_state(**base)

    def lines(self, state: ViewState, rows: int = 30) -> list[str]:
        return strip_ansi(render_pane("left", state, 32, rows)).split("\n")

    def bar_rows(self, lines: list[str]) -> list[int]:
        return [y for y, line in enumerate(lines) if line.endswith(self.BAR)]

    def thumb_rows(self, lines: list[str]) -> list[int]:
        return [y for y, line in enumerate(lines) if line.endswith("█")]

    def test_the_bar_is_drawn_only_while_the_entries_overflow(self) -> None:
        self.assertEqual(self.bar_rows(self.lines(multi_state(dropdown_open=True, dropdown_mode="list"))), [])
        self.assertTrue(self.bar_rows(self.lines(self.state())))

    def test_the_bar_sits_in_the_right_edge_and_every_line_keeps_the_pane_width(self) -> None:
        lines = self.lines(self.state())
        top = lines.index(next(line for line in lines if line.startswith("┌")))
        bottom = lines.index(next(line for line in lines if line.startswith("└")))
        for y in range(top, bottom + 1):
            self.assertEqual(display_width(lines[y]), 32, lines[y])
        self.assertTrue(all(lines[y][-1:] in self.BAR for y in range(top + 3, bottom)))  # every scrolling row has its bar cell
        self.assertTrue(lines[top + 1].endswith("│"))  # the search row keeps its border, and so does ALL below it
        self.assertTrue(lines[top + 2].endswith("│"))

    def test_the_thumb_follows_the_cursor_to_the_top_and_the_bottom(self) -> None:
        state = self.state()
        state.dropdown_cursor = 1  # the first workspace
        top = self.thumb_rows(self.lines(state))
        state.dropdown_cursor = len(ui_mod.dropdown_entries(state)) - 1  # the last one
        bottom = self.thumb_rows(self.lines(state))
        self.assertTrue(top and bottom)
        self.assertLess(top[0], bottom[0])  # the thumb moved down the track
        self.assertEqual(bottom[-1], self.bar_rows(self.lines(state))[-1])  # and reached the window's last row
        self.assertEqual(len(top), len(bottom))  # the same size at either end

    def test_the_thumb_is_placed_by_the_share_of_rows_that_are_shown(self) -> None:
        self.assertEqual(scroll_thumb(10, 0, 4), (0, 2))
        self.assertEqual(scroll_thumb(10, 3, 4), (1, 2))
        self.assertEqual(scroll_thumb(10, 6, 4), (2, 2))
        self.assertIsNone(scroll_thumb(4, 0, 4))
        self.assertIsNone(scroll_thumb(3, 0, 4))

    def test_a_wide_name_in_a_scrolling_box_keeps_the_bar_in_the_last_column(self) -> None:
        wide = self.state(workspaces=[ALL_WORKSPACES] + [f"/w/{'한글' * 12}{n:02d}" for n in range(12)], show_full_path=True)
        lines = self.lines(wide)
        for y in self.bar_rows(lines):
            self.assertEqual(display_width(lines[y]), 32, lines[y])

    def test_clicks_on_a_scrolled_box_hit_the_rows_they_are_drawn_on(self) -> None:
        state = self.state(show_full_path=True)
        state.dropdown_cursor = len(ui_mod.dropdown_entries(state)) - 1
        lines = self.lines(state)
        body_h = compute_geometry(state, 32, 30, pane="left").body_h
        plan, _offset = ui_mod._header_plan(state, body_h)
        entries = ui_mod.dropdown_entries(state)
        for y, (kind, index) in enumerate(plan[:body_h]):
            self.assertEqual(hit_test(state, 32, 30, 2, y, pane="left"), ui_mod._plan_hit((kind, index)))
            if kind == "entry":
                self.assertIn(entries[index].label, lines[y])

    def test_the_scrollbar_setting_off_draws_no_bar_and_keeps_the_borders(self) -> None:
        state = self.state(scrollbar=False)
        self.assertEqual(self.bar_rows(self.lines(state)), [])
        lines = self.lines(state)
        top = lines.index(next(line for line in lines if line.startswith("┌")))
        self.assertTrue(lines[top + 3].endswith("│"))  # a scrolling row has its plain border


def _conversations(count: int, workspace: str = "/w/one") -> list:
    return [replace(conv(f"c{n:02d}", workspace, title=f"chat {n:02d}"), provider="claude") for n in range(count)]


class ConversationScrollbarTests(unittest.TestCase):
    """The conversation list's scrollbar: a column at the panel's right edge, drawn only while the list overflows."""

    BAR = ("█", "░")
    # The list gets 8 rows: the pane's 14 less the header (title, button, Agents row, rule) and the two footer lines
    WIDTH, ROWS_SHOWN, LIST_ROWS = 32, 14, 8

    def state(self, **overrides) -> ViewState:
        base = dict(conversations=_conversations(12), workspaces=[ALL_WORKSPACES, "/w/one"])
        base.update(overrides)
        return multi_state(**base)

    def lines(self, state: ViewState) -> list[str]:
        return strip_ansi(render_pane("left", state, self.WIDTH, self.ROWS_SHOWN)).split("\n")

    def list_lines(self, state: ViewState) -> list[str]:
        return self.lines(state)[4:4 + self.LIST_ROWS]  # below the header, above the footer

    def bar_of(self, state: ViewState) -> list[str]:
        """The last character of each list row: the bar's cell, or the row's own text when there is no bar."""
        return [line[-1:] for line in self.list_lines(state)]

    def test_the_bar_is_drawn_only_while_the_list_overflows(self) -> None:
        self.assertTrue(all(cell in self.BAR for cell in self.bar_of(self.state())))
        few = self.state(conversations=_conversations(1))
        self.assertFalse(any(cell in self.BAR for cell in self.bar_of(few)))

    def test_every_line_keeps_the_panel_width_and_the_bar_is_in_the_last_column(self) -> None:
        for line in self.lines(self.state()):
            self.assertEqual(display_width(line), self.WIDTH, line)
        self.assertTrue(all(line[-1:] in self.BAR for line in self.list_lines(self.state())))

    def test_the_thumb_follows_the_selection_down_the_list(self) -> None:
        state = self.state()
        top = self.bar_of(state).index("█")
        state.selected = len(ui_mod.visible_items(state)) - 1  # the last conversation
        state.list_follow = True
        self.assertGreater(self.bar_of(state).index("█"), top)  # the thumb moved down the track
        self.assertIn("chat 11", "\n".join(self.list_lines(state)))  # and the list scrolled to it

    def test_the_setting_off_draws_no_bar_and_the_rows_keep_the_full_width(self) -> None:
        state = self.state(scrollbar=False)
        self.assertFalse(any(cell in self.BAR for cell in self.bar_of(state)))
        self.assertEqual(display_width(self.list_lines(state)[1]), self.WIDTH)

    def test_the_bar_column_takes_no_click_but_the_rows_still_select(self) -> None:
        state = self.state()
        render_pane("left", state, self.WIDTH, self.ROWS_SHOWN)
        self.assertEqual(hit_test(state, self.WIDTH, self.ROWS_SHOWN, self.WIDTH - 1, 6, pane="left"), Hit("list_bar"))
        self.assertEqual(hit_test(state, self.WIDTH, self.ROWS_SHOWN, 2, 6, pane="left").kind, "item")  # the row's text

    def test_korean_titles_and_a_search_snippet_keep_the_bar_in_its_column(self) -> None:
        conversations = _conversations(8)
        conversations[0] = replace(conversations[0], title="한글 제목이 아주 길어서 잘리는 대화 이름입니다")
        state = self.state(conversations=conversations, body_hits={("claude", "c00"): "검색 결과 문장 한 줄"},
                           body_query="검색")  # the first conversation is a three-row item, and it is in the window
        lines = self.lines(state)
        for line in lines:
            self.assertEqual(display_width(line), self.WIDTH, line)
        self.assertTrue(any("검색 결과" in line for line in lines))  # the three-row item shows its snippet
        self.assertTrue(all(line[-1:] in self.BAR for line in self.list_lines(state)))


class WorkspaceSortAppTests(unittest.TestCase):
    """The workspace order saved in config.json: read at start, and applied to a running desk without a restart."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Path(self.tmp.name) / "config"
        self.config.mkdir()
        self.projects = Path(self.tmp.name) / "projects"  # empty: only the conversations' folders are listed
        self.projects.mkdir()
        self.profile = replace(desk_mod.desk_cli_profile(default="claude", which=which_all), config_dir=self.config)
        discover = mock.patch.object(app_mod, "discover_workspaces",
                                     side_effect=functools.partial(discover_workspaces, project_root=self.projects))
        discover.start()
        self.addCleanup(discover.stop)

    def make_app(self) -> App:
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        return App(interval=15.0, fd=slave, profile=self.profile)

    def save(self, changes: dict) -> None:
        (self.config / desk_mod.CONFIG_FILE).write_text(json.dumps(changes), encoding="utf-8")

    def test_the_saved_order_is_read_at_start(self) -> None:
        self.save({"workspace_sort": "name"})
        self.assertEqual(self.make_app().state.workspace_sort, "name")
        self.assertEqual(self.make_app().state.workspace_sort, "name")

    def test_a_changed_order_re_sorts_the_running_list_and_keeps_the_workspace(self) -> None:
        app = self.make_app()
        app.state.conversations = [conv("c1", "/w/zeta", last_modified_time=_day(9)),
                                   conv("c2", "/w/alpha", last_modified_time=_day(2))]
        app.state.workspaces = discover_workspaces(app.state.conversations, project_root=self.projects)
        app.state.workspace_index = app.state.workspaces.index("/w/alpha")
        self.assertEqual(app.state.workspaces, [ALL_WORKSPACES, "/w/zeta", "/w/alpha"])  # recent, the default
        self.save({"workspace_sort": "name"})
        app._settings_mtime = -2  # the file's mtime may not have moved in this test: read it again
        app._sync_settings()
        self.assertEqual(app.state.workspaces, [ALL_WORKSPACES, "/w/alpha", "/w/zeta"])
        self.assertEqual(app.state.workspace, "/w/alpha")  # still the active workspace
        self.save({"workspace_sort": "created"})
        app._settings_mtime = -2
        app._sync_settings()
        self.assertEqual(app.state.workspaces, [ALL_WORKSPACES, "/w/zeta", "/w/alpha"])
        self.assertEqual(app.state.workspace, "/w/alpha")


if __name__ == "__main__":
    unittest.main()
