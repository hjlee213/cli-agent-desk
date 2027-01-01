"""Tests for workspace add / remove / hide: the preferences file, Tab completion, the dropdown views, and their App flows."""

from __future__ import annotations

import functools
import json
import os
import pty
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import __main__ as cli  # noqa: E402
from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk import ui as ui_mod  # noqa: E402
from cli_agent_desk import workspace_store as wsp  # noqa: E402
from cli_agent_desk._storage import config_dir  # noqa: E402
from cli_agent_desk.app import App  # noqa: E402
from cli_agent_desk.data import ALL_WORKSPACES, ContextStats, discover_workspaces  # noqa: E402
from cli_agent_desk.keys import MouseEvent  # noqa: E402
from cli_agent_desk.ui import (  # noqa: E402
    BUTTON_ROW,
    DropdownEntry,
    Hit,
    ViewState,
    _add_box_height,
    _tail_fit,
    compute_geometry,
    dropdown_entries,
    display_width,
    hit_test,
    render_pane,
    render_screen,
    strip_ansi,
)
from helpers import conv  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
COLS, ROWS = 120, 35


# --------------------------------------------------------------------------
# Config directory and default path
# --------------------------------------------------------------------------

class ConfigDirTests(unittest.TestCase):
    def test_respects_xdg_config_home(self) -> None:
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/xdg/config"}):
            self.assertEqual(config_dir(), Path("/xdg/config"))

    def test_empty_or_unset_falls_back_to_home_config(self) -> None:
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": ""}):
            self.assertEqual(config_dir(), Path.home() / ".config")
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("XDG_CONFIG_HOME", None)
            self.assertEqual(config_dir(), Path.home() / ".config")


class DefaultPathTests(unittest.TestCase):
    """DEFAULT_WORKSPACES_PATH is computed at import time, so check it in a fresh interpreter."""

    def default_path(self, xdg: str | None) -> str:
        env = dict(os.environ, PYTHONPATH=str(REPO))
        env.pop("XDG_CONFIG_HOME", None)
        if xdg is not None:
            env["XDG_CONFIG_HOME"] = xdg
        code = "from cli_agent_desk.workspace_store import DEFAULT_WORKSPACES_PATH as p; print(p)"
        proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
        return proc.stdout.strip()

    def test_uses_xdg_config_home(self) -> None:
        self.assertEqual(self.default_path("/xdg/cfg"), str(Path("/xdg/cfg") / "cli-agent-desk" / "agy" / "workspaces.json"))

    def test_empty_xdg_config_home_falls_back_to_home(self) -> None:
        self.assertEqual(
            self.default_path(""),
            str(Path.home() / ".config" / "cli-agent-desk" / "agy" / "workspaces.json"),
        )


# --------------------------------------------------------------------------
# Reading and writing the preferences file
# --------------------------------------------------------------------------

class ReadWorkspacePrefsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "workspaces.json"

    def write_raw(self, text: str) -> None:
        self.path.write_text(text, encoding="utf-8")

    def test_missing_file_gives_empty_prefs(self) -> None:
        self.assertEqual(wsp.read_workspace_prefs(self.path), wsp.WorkspacePrefs())

    def test_corrupt_json_gives_empty_prefs(self) -> None:
        self.write_raw("{not json")
        self.assertEqual(wsp.read_workspace_prefs(self.path), wsp.WorkspacePrefs())

    def test_non_dict_top_level_gives_empty_prefs(self) -> None:
        self.write_raw(json.dumps(["/a", "/b"]))
        self.assertEqual(wsp.read_workspace_prefs(self.path), wsp.WorkspacePrefs())

    def test_wrong_types_are_ignored_per_field(self) -> None:
        self.write_raw(json.dumps({"added": "/a", "hidden": 3}))
        self.assertEqual(wsp.read_workspace_prefs(self.path), wsp.WorkspacePrefs())

    def test_unreadable_path_gives_empty_prefs(self) -> None:
        self.assertEqual(wsp.read_workspace_prefs(self.dir), wsp.WorkspacePrefs())  # a directory, not a file

    def test_non_string_entries_blanks_and_all_are_dropped(self) -> None:
        self.write_raw(json.dumps({"added": [" /a ", 7, None, "", "   ", "ALL", "/b"], "hidden": ["/h"]}))
        prefs = wsp.read_workspace_prefs(self.path)
        self.assertEqual(prefs.added, ("/a", "/b"))
        self.assertEqual(prefs.hidden, ("/h",))

    def test_trailing_slashes_are_stripped_but_root_is_kept(self) -> None:
        self.write_raw(json.dumps({"added": ["/a/", "/", "//"], "hidden": ["/h//"]}))
        prefs = wsp.read_workspace_prefs(self.path)
        self.assertEqual(prefs.added, ("/a", "/"))
        self.assertEqual(prefs.hidden, ("/h",))

    def test_spellings_of_one_folder_are_kept_once(self) -> None:
        self.write_raw(json.dumps({"added": ["/a//app/", "/a/app", "/a/./app", "./rel/"], "hidden": ["/h/", "/h//"]}))
        prefs = wsp.read_workspace_prefs(self.path)
        self.assertEqual(prefs.added, ("/a/app", "rel"))
        self.assertEqual(prefs.hidden, ("/h",))

    def test_duplicates_are_removed_keeping_first_order(self) -> None:
        self.write_raw(json.dumps({"added": ["/b", "/a", "/b/", "/a"], "hidden": ["/x", "/x"]}))
        prefs = wsp.read_workspace_prefs(self.path)
        self.assertEqual(prefs.added, ("/b", "/a"))
        self.assertEqual(prefs.hidden, ("/x",))


class WriteWorkspacePrefsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "desk-agy" / "workspaces.json"

    def test_round_trip_and_creates_the_parent_directory(self) -> None:
        prefs = wsp.WorkspacePrefs(added=("/a", "/b"), hidden=("/h",))
        wsp.write_workspace_prefs(prefs, self.path)
        self.assertEqual(wsp.read_workspace_prefs(self.path), prefs)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"added": ["/a", "/b"], "hidden": ["/h"]})

    def test_replace_goes_through_os_replace_looked_up_at_call_time(self) -> None:
        with mock.patch("cli_agent_desk.workspace_store.os.replace", wraps=os.replace) as spy:
            wsp.write_workspace_prefs(wsp.WorkspacePrefs(added=("/a",)), self.path)
        spy.assert_called_once()
        self.assertEqual(spy.call_args[0][1], self.path)

    def test_failed_replace_keeps_the_old_file_and_leaves_no_temp_file(self) -> None:
        wsp.write_workspace_prefs(wsp.WorkspacePrefs(added=("/old",)), self.path)
        with mock.patch("cli_agent_desk.workspace_store.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                wsp.write_workspace_prefs(wsp.WorkspacePrefs(added=("/new",)), self.path)
        self.assertEqual(wsp.read_workspace_prefs(self.path), wsp.WorkspacePrefs(added=("/old",)))
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["workspaces.json"])


# --------------------------------------------------------------------------
# Path normalization and the pure preference helpers
# --------------------------------------------------------------------------

class NormalizeWorkspacePathTests(unittest.TestCase):
    def test_blank_input_is_empty(self) -> None:
        self.assertEqual(wsp.normalize_workspace_path(""), "")
        self.assertEqual(wsp.normalize_workspace_path("   "), "")

    def test_tilde_expands_to_home(self) -> None:
        self.assertEqual(wsp.normalize_workspace_path("~"), os.path.abspath(os.path.expanduser("~")))

    def test_tilde_project_drops_the_trailing_slash(self) -> None:
        self.assertEqual(wsp.normalize_workspace_path("~/Project/"), str(Path.home() / "Project"))

    def test_dot_dot_and_surrounding_spaces_are_resolved(self) -> None:
        self.assertEqual(wsp.normalize_workspace_path("  /a/b/../c/  "), "/a/c")

    def test_root_stays_root(self) -> None:
        self.assertEqual(wsp.normalize_workspace_path("/"), "/")


class PurePrefHelperTests(unittest.TestCase):
    def test_add_appends_and_unhides(self) -> None:
        prefs = wsp.WorkspacePrefs(added=("/a",), hidden=("/b", "/c"))
        new, norm = wsp.add_workspace(prefs, "/b/")
        self.assertEqual(norm, "/b")
        self.assertEqual(new.added, ("/a", "/b"))
        self.assertEqual(new.hidden, ("/c",))
        self.assertEqual(prefs, wsp.WorkspacePrefs(added=("/a",), hidden=("/b", "/c")))  # the input is untouched

    def test_add_twice_changes_nothing_the_second_time(self) -> None:
        once, _ = wsp.add_workspace(wsp.WorkspacePrefs(), "/a")
        twice, norm = wsp.add_workspace(once, "/a")
        self.assertEqual(norm, "/a")
        self.assertEqual(twice.added, ("/a",))

    def test_add_ignores_blank_and_all(self) -> None:
        prefs = wsp.WorkspacePrefs(added=("/a",))
        self.assertEqual(wsp.add_workspace(prefs, "   "), (prefs, ""))
        self.assertEqual(wsp.add_workspace(prefs, ALL_WORKSPACES), (prefs, ""))

    def test_remove_keeps_hidden_alone(self) -> None:
        prefs = wsp.WorkspacePrefs(added=("/a", "/b"), hidden=("/a",))
        new = wsp.remove_workspace(prefs, "/a")
        self.assertEqual(new.added, ("/b",))
        self.assertEqual(new.hidden, ("/a",))

    def test_hide_adds_once_and_ignores_all_and_blank(self) -> None:
        prefs = wsp.hide_workspace(wsp.WorkspacePrefs(), "/a")
        self.assertEqual(prefs.hidden, ("/a",))
        self.assertEqual(wsp.hide_workspace(prefs, "/a").hidden, ("/a",))
        self.assertEqual(wsp.hide_workspace(prefs, ALL_WORKSPACES), prefs)
        self.assertEqual(wsp.hide_workspace(prefs, ""), prefs)

    def test_unhide_removes_only_from_hidden(self) -> None:
        prefs = wsp.WorkspacePrefs(added=("/a",), hidden=("/a", "/b"))
        new = wsp.unhide_workspace(prefs, "/a")
        self.assertEqual(new, wsp.WorkspacePrefs(added=("/a",), hidden=("/b",)))


# --------------------------------------------------------------------------
# Tab completion
# --------------------------------------------------------------------------

class CompleteDirectoryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("Project", "Pictures", "Zeta", ".cache"):
            (self.root / name).mkdir()
        (self.root / "notes.txt").write_text("not a folder", encoding="utf-8")
        # Keep HOME pointed at the temp tree so ``~`` completions are predictable.
        patch = mock.patch.dict(os.environ, {"HOME": str(self.root)})
        patch.start()
        self.addCleanup(patch.stop)

    def test_single_match_completes_with_a_trailing_slash(self) -> None:
        completed, names = wsp.complete_directory(f"{self.root}/Pro")
        self.assertEqual(completed, f"{self.root}/Project/")
        self.assertEqual(names, ["Project"])

    def test_several_matches_complete_to_the_common_prefix(self) -> None:
        completed, names = wsp.complete_directory(f"{self.root}/P")
        self.assertEqual(completed, f"{self.root}/P")
        self.assertEqual(names, ["Pictures", "Project"])

    def test_no_match_returns_the_input_unchanged(self) -> None:
        self.assertEqual(wsp.complete_directory(f"{self.root}/zz"), (f"{self.root}/zz", []))

    def test_files_are_not_offered(self) -> None:
        self.assertEqual(wsp.complete_directory(f"{self.root}/notes"), (f"{self.root}/notes", []))

    def test_missing_parent_returns_the_input_unchanged(self) -> None:
        self.assertEqual(wsp.complete_directory("/definitely/missing/x"), ("/definitely/missing/x", []))

    def test_trailing_slash_lists_every_visible_folder_sorted(self) -> None:
        completed, names = wsp.complete_directory(f"{self.root}/")
        self.assertEqual(completed, f"{self.root}/")
        self.assertEqual(names, ["Pictures", "Project", "Zeta"])  # .cache is hidden

    def test_dotfiles_only_appear_when_the_typed_name_starts_with_a_dot(self) -> None:
        completed, names = wsp.complete_directory(f"{self.root}/.c")
        self.assertEqual(completed, f"{self.root}/.cache/")
        self.assertEqual(names, [".cache"])

    def test_tilde_prefix_is_kept_as_typed(self) -> None:
        self.assertEqual(wsp.complete_directory("~/Pro"), ("~/Project/", ["Project"]))

    def test_bare_tilde_and_empty_input_mean_the_home_directory(self) -> None:
        expected = ("~/", ["Pictures", "Project", "Zeta"])
        self.assertEqual(wsp.complete_directory("~"), expected)
        self.assertEqual(wsp.complete_directory(""), expected)


# --------------------------------------------------------------------------
# Discovery with added / hidden
# --------------------------------------------------------------------------

class DiscoverWorkspacesTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name) / "Project"
        (self.project / "alpha").mkdir(parents=True)
        (self.project / "beta").mkdir()
        (self.project / ".hidden").mkdir()
        (self.project / "notes.txt").write_text("x", encoding="utf-8")
        self.alpha, self.beta = str(self.project / "alpha"), str(self.project / "beta")
        self.convs = [conv("a", "/w/two"), conv("b", "/w/one"), conv("c", "/w/two")]

    def test_defaults_keep_the_original_order(self) -> None:
        self.assertEqual(
            discover_workspaces(self.convs, project_root=self.project),
            [ALL_WORKSPACES, "/w/two", "/w/one", self.alpha, self.beta],
        )

    def test_added_comes_after_conversations_and_before_project_folders(self) -> None:
        result = discover_workspaces(self.convs, project_root=self.project, added=["/w/extra", "/w/one"])
        self.assertEqual(result, [ALL_WORKSPACES, "/w/two", "/w/one", "/w/extra", self.alpha, self.beta])

    def test_added_keeps_its_own_order(self) -> None:
        result = discover_workspaces([], project_root=self.project, added=["/z", "/y"])
        self.assertEqual(result, [ALL_WORKSPACES, "/z", "/y", self.alpha, self.beta])

    def test_hidden_removes_paths_from_every_group(self) -> None:
        result = discover_workspaces(
            self.convs,
            project_root=self.project,
            added=["/w/extra"],
            hidden=["/w/two", self.alpha, "/w/extra"],
        )
        self.assertEqual(result, [ALL_WORKSPACES, "/w/one", self.beta])

    def test_all_is_never_hidden(self) -> None:
        result = discover_workspaces([], project_root=self.project, hidden=[ALL_WORKSPACES])
        self.assertEqual(result[0], ALL_WORKSPACES)
        self.assertEqual(result.count(ALL_WORKSPACES), 1)

    def test_hidden_wins_over_added(self) -> None:
        result = discover_workspaces([], project_root=self.project, added=["/w/two"], hidden=["/w/two"])
        self.assertNotIn("/w/two", result)

    def test_blank_entries_are_ignored(self) -> None:
        result = discover_workspaces([], project_root=self.project, added=[""], hidden=[""])
        self.assertEqual(result, [ALL_WORKSPACES, self.alpha, self.beta])


# --------------------------------------------------------------------------
# Dropdown model and rendering
# --------------------------------------------------------------------------

def dropdown_state(**overrides) -> ViewState:
    base = dict(workspaces=[ALL_WORKSPACES, "/w/one", "/w/two"], dropdown_open=True)
    base.update(overrides)
    return ViewState(**base)


class DropdownEntriesTests(unittest.TestCase):
    def test_list_mode_has_all_first_then_the_workspaces_and_no_add_or_full_path_row(self) -> None:
        entries = dropdown_entries(dropdown_state())
        self.assertEqual([entry.kind for entry in entries], ["workspace", "workspace", "workspace"])
        self.assertEqual(entries[0], DropdownEntry("workspace", ALL_WORKSPACES, "ALL workspaces"))
        self.assertEqual(entries[1], DropdownEntry("workspace", "/w/one", "one"))
        self.assertEqual(entries[2], DropdownEntry("workspace", "/w/two", "two"))

    def test_hidden_menu_shows_only_when_something_is_hidden(self) -> None:
        self.assertNotIn("hidden_menu", [e.kind for e in dropdown_entries(dropdown_state())])
        entries = dropdown_entries(dropdown_state(hidden_workspaces=("/w/a", "/w/b")))
        self.assertEqual(entries[-2], DropdownEntry("workspace", "/w/two", "two"))
        self.assertEqual(entries[-1], DropdownEntry("hidden_menu", "", "Hidden (2)…"))
        self.assertEqual(entries[0].value, ALL_WORKSPACES)

    def test_hidden_mode_lists_back_then_the_hidden_workspaces(self) -> None:
        entries = dropdown_entries(dropdown_state(dropdown_mode="hidden", hidden_workspaces=("/w/one",)))
        self.assertEqual(entries, [DropdownEntry("back", "", "← Back"), DropdownEntry("hidden_ws", "/w/one", "one")])

    def test_add_mode_has_no_rows(self) -> None:
        self.assertEqual(dropdown_entries(dropdown_state(dropdown_mode="add")), [])


class TailFitTests(unittest.TestCase):
    def test_short_text_is_unchanged(self) -> None:
        self.assertEqual(_tail_fit("abc", 5), "abc")

    def test_long_ascii_keeps_the_end_behind_an_ellipsis(self) -> None:
        self.assertEqual(_tail_fit("/home/u/Project/agy-tui", 8), "…agy-tui")

    def test_zero_width_is_empty_and_one_column_is_just_the_ellipsis(self) -> None:
        self.assertEqual(_tail_fit("abc", 0), "")
        self.assertEqual(_tail_fit("abc", 1), "…")

    def test_wide_korean_characters_count_two_columns(self) -> None:
        self.assertEqual(_tail_fit("한국어", 5), "…국어")

    def test_korean_paths_never_overflow_at_any_width(self) -> None:
        text = "/home/u/Project/한국어 프로젝트"
        for max_w in range(0, 14):
            with self.subTest(max_w=max_w):
                result = _tail_fit(text, max_w)
                self.assertLessEqual(display_width(result), max_w)
                if max_w and display_width(text) > max_w:
                    self.assertTrue(result.startswith("…"))

    def test_box_height_needs_three_rows_and_caps_at_five(self) -> None:
        self.assertEqual([_add_box_height(room) for room in (0, 2, 3, 4, 5, 9)], [0, 0, 3, 4, 5, 5])


def assert_frame_fits(test: unittest.TestCase, frame: str, cols: int, rows: int) -> None:
    lines = frame.split("\n")
    test.assertLessEqual(len(lines), rows, f"{cols}x{rows}: {len(lines)} lines")
    for number, line in enumerate(lines):
        test.assertLessEqual(display_width(line), cols, f"{cols}x{rows} line {number}: {strip_ansi(line)!r}")


class DropdownFrameTests(unittest.TestCase):
    SIZES = [(32, 30), (24, 10), (20, 6), (12, 4), (1, 1)]

    def mode_states(self) -> dict[str, ViewState]:
        workspaces = [ALL_WORKSPACES, "/home/u/Project/agy-tui", "/home/u/Project/한국어 프로젝트", "/w/three"]
        hidden = ("/w/old",)
        return {
            "list": dropdown_state(workspaces=workspaces, hidden_workspaces=hidden, dropdown_cursor=2),
            "add": dropdown_state(
                workspaces=workspaces,
                hidden_workspaces=hidden,
                dropdown_mode="add",
                workspace_input="/home/u/Project/한국어 프로젝트/하위 폴더 이름",
            ),
            "hidden": dropdown_state(
                workspaces=workspaces,
                hidden_workspaces=hidden,
                dropdown_mode="hidden",
                dropdown_cursor=1,
            ),
        }

    def test_every_mode_fits_the_exact_geometry_in_pane_and_standalone(self) -> None:
        for mode, state in self.mode_states().items():
            for cols, rows in self.SIZES:
                with self.subTest(mode=mode, cols=cols, rows=rows):
                    pane = render_pane("left", state, cols, rows)
                    assert_frame_fits(self, pane, cols, rows)
                    self.assertEqual(len(pane.split("\n")), rows)
                    assert_frame_fits(self, render_screen(state, cols, rows), cols, rows)

    def test_add_box_draws_header_input_and_hint_at_a_roomy_size(self) -> None:
        state = dropdown_state(dropdown_mode="add", workspace_input="/home/u/Project/x")
        plain = strip_ansi(render_pane("left", state, 32, 30))
        self.assertIn("┌", plain)
        self.assertIn("└", plain)
        self.assertIn("Add workspace path:", plain)
        self.assertIn("> /home/u/Project/x_", plain)
        self.assertIn("Tab complete · Enter save", plain)
        self.assertIn("Type path  Tab Complete  Enter Save  Esc Back", strip_ansi(render_screen(state, 120, 35)))

    def test_add_box_shows_the_end_of_a_long_path(self) -> None:
        state = dropdown_state(dropdown_mode="add", workspace_input="/" + "a" * 40 + "/last")
        plain = strip_ansi(render_pane("left", state, 24, 10))
        self.assertIn("> …", plain)
        self.assertIn("/last_", plain)

    def test_hidden_view_shows_back_and_dimmed_hidden_names(self) -> None:
        state = dropdown_state(dropdown_mode="hidden", hidden_workspaces=("/w/old",))
        plain = strip_ansi(render_pane("left", state, 32, 30))
        self.assertIn("← Back", plain)
        self.assertIn("  old", plain)
        self.assertIn("Enter/h Unhide", plain)

    def test_list_view_marks_added_folders_and_shows_hidden_menu_only_when_needed(self) -> None:
        state = dropdown_state(workspaces=[ALL_WORKSPACES, "/w/one", "/w/two"], added_workspaces=("/w/two",))
        plain = strip_ansi(render_pane("left", state, 32, 30))
        self.assertIn("two *", plain)
        self.assertNotIn("one *", plain)
        self.assertNotIn("Hidden (", plain)
        state.hidden_workspaces = ("/w/gone",)
        self.assertIn("Hidden (1)…", strip_ansi(render_pane("left", state, 32, 30)))


# --------------------------------------------------------------------------
# Hit testing in each dropdown mode
# --------------------------------------------------------------------------

class DropdownHitTests(unittest.TestCase):
    def test_add_mode_box_rows_are_edges_and_the_rows_below_it_are_the_list(self) -> None:
        state = dropdown_state(dropdown_mode="add")
        render_pane("left", state, 32, 30)
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW, pane="left").kind, "button")
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 1, pane="left").kind, "dropdown_edge")
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 5, pane="left").kind, "dropdown_edge")
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 6, pane="left").kind, "list_header")  # the rule under the box
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 7, pane="left"), Hit("item", 0))  # the New row, not outside

    def test_hidden_mode_rows_map_to_back_and_the_hidden_names(self) -> None:
        state = dropdown_state(dropdown_mode="hidden", hidden_workspaces=("/w/a", "/w/b"))
        render_pane("left", state, 32, 30)
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 1, pane="left").kind, "dropdown_edge")
        back = hit_test(state, 32, 30, 2, BUTTON_ROW + 2, pane="left")
        self.assertEqual((back.kind, back.index), ("dropdown", 0))
        first = hit_test(state, 32, 30, 2, BUTTON_ROW + 3, pane="left")
        self.assertEqual((first.kind, first.index), ("dropdown", 1))
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 5, pane="left").kind, "dropdown_edge")

    def test_list_mode_has_the_search_row_then_all_under_the_top_edge(self) -> None:
        state = dropdown_state(workspaces=[ALL_WORKSPACES, "/w/one"])
        render_pane("left", state, 32, 30)
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 2, pane="left"), Hit("dropdown_search"))
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 3, pane="left"), Hit("dropdown", 0))  # ALL, fixed
        self.assertEqual(hit_test(state, 32, 30, 2, BUTTON_ROW + 4, pane="left"), Hit("dropdown", 1))  # one


# --------------------------------------------------------------------------
# App flows (keyboard and mouse) against an isolated workspaces file
# --------------------------------------------------------------------------

class WorkspaceAppHarness(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.projects = root / "Project"
        (self.projects / "alpha").mkdir(parents=True)
        (self.projects / "beta").mkdir()
        self.extra = root / "extra"
        self.extra.mkdir()
        self.prefs_path = root / "config" / "desk-agy" / "workspaces.json"
        self.convs = [conv("a", "/w/one"), conv("b", "/w/two")]
        # The real discover_workspaces binds PROJECT_ROOT as a default at definition time,
        # so point the app at a temp ~/Project by passing it explicitly.
        discover = functools.partial(discover_workspaces, project_root=self.projects)
        patches = [
            mock.patch.object(app_mod, "load_conversations", side_effect=lambda *a, **k: list(self.convs)),
            mock.patch.object(app_mod, "load_quota", return_value=None),
            mock.patch.object(app_mod, "discover_workspaces", side_effect=discover),
            mock.patch.object(App, "_size", return_value=(COLS, ROWS)),
            mock.patch.object(App, "_run_agy"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.app = self.make_app()
        self.app.refresh_data()

    def slave_fd(self) -> int:
        """A pty end for App(fd=...), so no test reads the real stdin."""
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        return slave

    def make_app(self) -> App:
        return App(interval=15.0, fd=self.slave_fd(), mode="standalone", workspaces_path=self.prefs_path)

    def seed(self, added=(), hidden=()) -> None:
        wsp.write_workspace_prefs(wsp.WorkspacePrefs(tuple(added), tuple(hidden)), self.prefs_path)
        self.app.refresh_data()

    def keys(self, *keys: str) -> None:
        for key in keys:
            self.app._handle_key(key)

    def type_text(self, text: str) -> None:
        for ch in text:
            self.app._handle_key(ch)

    def render(self) -> str:
        return render_screen(self.app.state, COLS, ROWS)

    def click(self, x: int, y: int) -> None:
        self.app._handle_mouse(MouseEvent(0, x + 1, y + 1, True))

    def wheel(self, x: int, y: int, up: bool) -> None:
        self.app._handle_mouse(MouseEvent(64 if up else 65, x + 1, y + 1, True))

    def prefs(self) -> wsp.WorkspacePrefs:
        return wsp.read_workspace_prefs(self.prefs_path)

    def entry_index(self, kind: str, value: str = "") -> int:
        """Row index of the open box's entry of ``kind`` (and ``value`` for a workspace): ALL comes first."""
        return next(i for i, e in enumerate(dropdown_entries(self.app.state)) if e.kind == kind and (not value or e.value == value))

    def select_in_dropdown(self, path: str) -> None:
        self.app.state.dropdown_cursor = self.entry_index("workspace", path)

    def button_y(self) -> int:
        """Screen row of the workspace button: the list panel starts under the top bar."""
        return compute_geometry(self.app.state, COLS, ROWS).body_y + BUTTON_ROW

    def search_y(self) -> int:
        """Screen row of the search row: the top edge is one row under the button, and the search row is under it."""
        return self.button_y() + 2

    def add_button_x(self) -> int:
        """A column on the [+ Add] button: the list panel is the left column, and the button sits before its right border."""
        width = compute_geometry(self.app.state, COLS, ROWS).columns[0][2]
        return ui_mod._search_add_span(width)[0] + 1

    def option_y(self, index: int) -> int:
        """Screen row of dropdown row ``index`` in list or hidden mode: the top edge is one row under the button.

        The list's head rows (the search row, then ALL) stay above the scrolling rows, which start under them.
        """
        self.render()
        state = self.app.state
        if state.dropdown_mode == "list" and index == 0:
            return self.button_y() + 3  # ALL, under the search row
        return self.button_y() + 2 + len(ui_mod._box_head(state)) + index - state.dropdown_offset


class AddWorkspaceFlowTests(WorkspaceAppHarness):
    def test_typed_path_with_tab_completion_persists_switches_and_starts_a_session_there(self) -> None:
        alpha = str(self.projects / "alpha")
        self.keys("w", "a")
        self.type_text(str(self.projects) + "/al")
        self.keys("\t")
        self.assertEqual(self.app.state.workspace_input, alpha + "/")
        self.keys("\r")
        self.assertEqual(self.prefs().added, (alpha,))
        self.assertFalse(self.app.state.dropdown_open)
        self.assertEqual(self.app.state.workspace, alpha)
        self.assertEqual(self.app.state.message, "added workspace: alpha")
        self.keys("n")
        self.app._run_agy.assert_called_once_with([], alpha)

    def test_clicking_add_workspace_opens_the_text_box_and_enter_saves(self) -> None:
        self.render()
        self.click(2, self.button_y())  # the Workspace button
        state = self.app.state
        self.assertTrue(state.dropdown_open)
        self.render()
        self.click(self.add_button_x(), self.search_y())  # the [+ Add] button on the search row, above ALL
        self.assertEqual(state.dropdown_mode, "add")
        self.assertIn("Add workspace path:", strip_ansi(self.render()))
        self.type_text(str(self.extra))
        self.keys("\r")
        self.assertEqual(self.prefs().added, (str(self.extra),))
        self.assertEqual(state.workspace, str(self.extra))

    def test_empty_and_missing_paths_keep_the_box_open_with_a_message(self) -> None:
        self.keys("w", "a", "\r")
        self.assertEqual(self.app.state.message, "enter a directory path")
        self.assertEqual(self.app.state.dropdown_mode, "add")
        missing = str(self.projects / "nope")
        self.type_text(missing)
        self.keys("\r")
        self.assertEqual(self.app.state.message, f"not a directory: {missing}")
        self.assertEqual(self.app.state.dropdown_mode, "add")
        self.assertEqual(self.app.state.workspace_input, missing)
        self.assertFalse(self.prefs_path.exists())

    def test_tab_completion_lists_matches_and_extends_to_the_common_prefix(self) -> None:
        (self.projects / "alpine").mkdir()
        self.keys("w", "a")
        self.type_text(str(self.projects) + "/al")
        self.keys("\t")
        self.assertEqual(self.app.state.workspace_input, str(self.projects / "alp"))
        self.assertEqual(self.app.state.message, "2 matches: alpha, alpine")

    def test_tab_with_no_match_says_so_and_keeps_the_text(self) -> None:
        self.keys("w", "a")
        self.type_text(str(self.projects / "zzz"))
        self.keys("\t")
        self.assertEqual(self.app.state.message, "no matching directory")
        self.assertEqual(self.app.state.workspace_input, str(self.projects / "zzz"))

    def test_backspace_and_ctrl_u_edit_the_path(self) -> None:
        self.keys("w", "a")
        self.type_text("abc")
        self.keys("\x7f")
        self.assertEqual(self.app.state.workspace_input, "ab")
        self.keys("\x15")
        self.assertEqual(self.app.state.workspace_input, "")

    def test_escape_leaves_the_box_and_keeps_the_dropdown_open(self) -> None:
        self.keys("w", "a", "x", "esc")
        state = self.app.state
        self.assertEqual(state.dropdown_mode, "list")
        self.assertEqual(state.workspace_input, "")
        self.assertTrue(state.dropdown_open)

    def test_typing_letters_in_the_box_does_not_trigger_dropdown_commands(self) -> None:
        self.keys("w", "a")
        self.type_text("hdHwq")  # h, d, H, w and q are commands in the list but text here
        self.assertEqual(self.app.state.workspace_input, "hdHwq")
        self.assertTrue(self.app.state.dropdown_open)

    def test_adding_a_hidden_folder_unhides_it(self) -> None:
        self.seed(hidden=[str(self.projects / "alpha")])
        self.keys("w", "a")
        self.type_text(str(self.projects / "alpha"))
        self.keys("\r")
        self.assertEqual(self.prefs().hidden, ())
        self.assertEqual(self.prefs().added, (str(self.projects / "alpha"),))

    def test_a_failed_save_keeps_the_path_in_the_box_for_a_retry(self) -> None:
        self.keys("w", "a")
        self.type_text(str(self.extra))
        with mock.patch.object(app_mod, "write_workspace_prefs", side_effect=OSError("disk full")):
            self.keys("\r")
        self.assertIn("could not save workspaces: disk full", self.app.state.message)
        self.assertEqual(self.app.state.dropdown_mode, "add")
        self.assertEqual(self.app.state.added_workspaces, ())
        self.keys("\r")  # the second attempt goes through
        self.assertEqual(self.prefs().added, (str(self.extra),))

    def test_wheel_does_not_move_the_cursor_while_the_box_is_open(self) -> None:
        self.keys("w", "a")
        self.render()
        before = self.app.state.dropdown_cursor
        self.wheel(2, 3, up=False)
        self.assertEqual(self.app.state.dropdown_cursor, before)


class RemoveHideFlowTests(WorkspaceAppHarness):
    def test_removing_a_user_added_folder_persists_and_drops_it(self) -> None:
        self.seed(added=[str(self.extra)])
        self.keys("w")
        self.select_in_dropdown(str(self.extra))
        self.keys("d")
        self.assertNotIn(str(self.extra), self.app.state.workspaces)
        self.assertEqual(self.prefs().added, ())
        self.assertEqual(self.app.state.message, "removed workspace: extra")

    def test_removing_a_user_added_folder_that_conversations_use_says_it_still_shows(self) -> None:
        self.seed(added=["/w/one"])
        self.keys("w")
        self.select_in_dropdown("/w/one")
        self.keys("d")
        self.assertEqual(self.prefs().added, ())
        self.assertIn("/w/one", self.app.state.workspaces)
        self.assertIn("still auto-discovered", self.app.state.message)

    def test_removing_an_auto_discovered_folder_only_explains_how_to_hide_it(self) -> None:
        self.keys("w")
        self.select_in_dropdown(str(self.projects / "alpha"))
        self.keys("d")
        self.assertEqual(self.app.state.message, "auto-discovered workspace: press h to hide")
        self.assertFalse(self.prefs_path.exists())
        self.assertIn(str(self.projects / "alpha"), self.app.state.workspaces)

    def test_removing_all_or_an_action_row_is_refused(self) -> None:
        self.keys("w", "d")
        self.assertEqual(self.app.state.message, "cannot remove this item")
        self.keys("esc", "w")
        self.select_in_dropdown("/w/two")
        self.keys("w")
        self.app.state.dropdown_cursor = self.entry_index("workspace", ALL_WORKSPACES)
        self.keys("d")
        self.assertEqual(self.app.state.message, "cannot remove this item")

    def test_hiding_removes_a_workspace_from_the_dropdown_and_the_cycle_and_persists(self) -> None:
        self.keys("w")
        self.select_in_dropdown("/w/one")
        self.keys("h")
        self.assertNotIn("/w/one", self.app.state.workspaces)
        self.assertEqual(self.prefs().hidden, ("/w/one",))
        self.assertEqual(self.app.state.message, "hidden: one (H to view hidden)")
        self.keys("esc")
        seen = set()
        for _ in range(len(self.app.state.workspaces) * 2):
            self.keys("right")
            seen.add(self.app.state.workspace)
        self.assertNotIn("/w/one", seen)

    def test_hiding_the_active_workspace_falls_back_to_all(self) -> None:
        self.keys("w")
        self.select_in_dropdown("/w/two")
        self.keys("\r")
        self.assertEqual(self.app.state.workspace, "/w/two")
        self.keys("w", "h")
        self.assertEqual(self.app.state.workspace, ALL_WORKSPACES)
        self.assertEqual(self.prefs().hidden, ("/w/two",))

    def test_hiding_another_workspace_keeps_the_active_one(self) -> None:
        self.keys("w")
        self.select_in_dropdown("/w/two")
        self.keys("\r")
        self.keys("w")
        self.select_in_dropdown("/w/one")
        self.keys("h")
        self.assertEqual(self.app.state.workspace, "/w/two")

    def test_hiding_all_is_refused_and_writes_nothing(self) -> None:
        self.keys("w", "h")
        self.assertEqual(self.app.state.message, "cannot hide ALL workspaces")
        self.assertFalse(self.prefs_path.exists())

    def test_capital_h_without_hidden_workspaces_says_so(self) -> None:
        self.keys("w", "H")
        self.assertEqual(self.app.state.dropdown_mode, "list")
        self.assertEqual(self.app.state.message, "no hidden workspaces")


class HiddenViewFlowTests(WorkspaceAppHarness):
    def test_capital_h_opens_the_hidden_view_and_h_unhides(self) -> None:
        self.seed(hidden=["/w/one"])
        self.keys("w", "H")
        self.assertEqual(self.app.state.dropdown_mode, "hidden")
        self.keys("down", "h")
        self.assertEqual(self.app.state.dropdown_mode, "list")  # nothing hidden is left
        self.assertEqual(self.prefs().hidden, ())
        self.assertIn("/w/one", self.app.state.workspaces)
        self.assertEqual(self.app.state.message, "unhidden: one")

    def test_enter_unhides_the_highlighted_workspace(self) -> None:
        self.seed(hidden=["/w/one", "/w/two"])
        self.keys("w", "H", "down", "\r")
        self.assertEqual(self.prefs().hidden, ("/w/two",))
        self.assertEqual(self.app.state.dropdown_mode, "hidden")  # one left, stay in the view
        self.assertEqual(self.app.state.dropdown_cursor, 1)

    def test_enter_on_back_returns_to_the_list(self) -> None:
        self.seed(hidden=["/w/one"])
        self.keys("w", "H", "\r")
        self.assertEqual(self.app.state.dropdown_mode, "list")
        self.assertTrue(self.app.state.dropdown_open)

    def test_escape_leaves_the_hidden_view_but_keeps_the_dropdown_open(self) -> None:
        self.seed(hidden=["/w/one"])
        self.keys("w", "H", "esc")
        self.assertEqual(self.app.state.dropdown_mode, "list")
        self.assertTrue(self.app.state.dropdown_open)

    def test_clicking_hidden_menu_then_the_workspace_unhides_it(self) -> None:
        self.seed(hidden=["/w/one"])
        self.render()
        self.click(2, self.button_y())
        state = self.app.state
        self.render()
        self.click(2, self.option_y(self.entry_index("hidden_menu")))
        self.assertEqual(state.dropdown_mode, "hidden")
        self.click(2, self.option_y(1))  # the first hidden workspace, below the back row
        self.assertEqual(state.dropdown_mode, "list")
        self.assertEqual(self.prefs().hidden, ())

    def test_hidden_menu_label_counts_the_hidden_workspaces(self) -> None:
        self.seed(hidden=["/w/one", "/w/two"])
        self.keys("w")
        self.assertIn("Hidden (2)…", strip_ansi(self.render()))

    def test_deleting_a_hidden_user_added_folder_removes_it_completely(self) -> None:
        self.seed(added=["/w/extra"], hidden=["/w/extra"])
        self.keys("w", "H", "down", "d")
        prefs = self.prefs()
        self.assertEqual(prefs.added, ())
        self.assertEqual(prefs.hidden, ())
        self.assertNotIn("/w/extra", self.app.state.workspaces)
        self.assertEqual(self.app.state.dropdown_mode, "list")

    def test_deleting_a_hidden_folder_that_was_never_added_only_offers_unhide(self) -> None:
        self.seed(hidden=["/w/one"])
        self.keys("w", "H", "down", "d")
        self.assertEqual(self.app.state.message, "press Enter or h to unhide")
        self.assertEqual(self.prefs().hidden, ("/w/one",))
        self.assertEqual(self.app.state.dropdown_mode, "hidden")


class PersistenceTests(WorkspaceAppHarness):
    def test_a_hidden_workspace_stays_hidden_in_a_new_app_process(self) -> None:
        self.keys("w")
        self.select_in_dropdown("/w/one")
        self.keys("h")
        fresh = App(interval=15.0, fd=self.slave_fd(), mode="standalone", workspaces_path=self.prefs_path)
        self.assertEqual(fresh.state.hidden_workspaces, ("/w/one",))
        with mock.patch.object(app_mod, "load_transcript", return_value=([], ContextStats(conversation_id="a"))):
            snapshot = app_mod.build_snapshot(15.0, workspaces_path=self.prefs_path)
        self.assertNotIn("/w/one", snapshot.workspaces)
        pane = app_mod.build_pane_snapshot("left", 15.0, workspaces_path=self.prefs_path)
        self.assertNotIn("/w/one", pane.workspaces)

    def test_refresh_picks_up_changes_made_by_another_pane(self) -> None:
        self.seed()
        wsp.write_workspace_prefs(wsp.WorkspacePrefs(hidden=("/w/two",)), self.prefs_path)  # another process wrote this
        self.app.refresh_data()
        self.assertNotIn("/w/two", self.app.state.workspaces)

    def test_without_a_path_the_preferences_stay_in_memory(self) -> None:
        app = App(interval=15.0, fd=self.slave_fd(), mode="standalone")
        app.state.conversations = list(self.convs)
        app.state.added_workspaces = ("/w/extra",)
        self.assertTrue(app._commit_workspace_prefs(wsp.WorkspacePrefs(added=("/w/extra",), hidden=("/w/one",))))
        self.assertFalse(self.prefs_path.exists())
        self.assertNotIn("/w/one", app.state.workspaces)


# --------------------------------------------------------------------------
# CLI flag and tmux threading
# --------------------------------------------------------------------------

class FakeTmux:
    """Records tmux argv; ``has-session`` reports no session and new panes get fresh ids."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self._pane_ids = iter(f"%{n}" for n in range(100))

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(argv)
        sub = argv[3]
        if sub == "has-session":
            return subprocess.CompletedProcess(argv, 1, "", "")
        out = ""
        if sub in ("new-session", "split-window"):
            out = next(self._pane_ids)
        elif sub == "display-message":
            out = "@1"
        return subprocess.CompletedProcess(argv, 0, out, "")

    def respawn_commands(self) -> list[str]:
        return [argv[-1] for argv in self.calls if argv[3] == "respawn-pane"]


class CliAndTmuxThreadingTests(unittest.TestCase):
    def test_workspaces_file_defaults_to_the_config_path(self) -> None:
        args = cli.build_parser().parse_args([])
        self.assertEqual(args.workspaces_file, wsp.DEFAULT_WORKSPACES_PATH)

    def test_workspaces_file_accepts_a_custom_path(self) -> None:
        args = cli.build_parser().parse_args(["--workspaces-file", "/tmp/w.json"])
        self.assertEqual(args.workspaces_file, Path("/tmp/w.json"))

    def test_sidebar_args_adds_the_file_only_when_given(self) -> None:
        self.assertNotIn("--workspaces-file", tl.sidebar_args(Path("/s/a.json"), "%7", 15))
        with_file = tl.sidebar_args(Path("/s/a.json"), "%7", 15, workspaces_path=Path("/c/w.json"))
        self.assertEqual(with_file[-2:], ["--workspaces-file", "/c/w.json"])

    def test_sidebar_args_keeps_the_layout_flag_pairing_when_both_are_given(self) -> None:
        both = tl.sidebar_args(Path("/s/a.json"), "%7", 15, Path("/s/l.json"), Path("/c/w.json"))
        self.assertEqual(both[-4:], ["--layout-file", "/s/l.json", "--workspaces-file", "/c/w.json"])
        layout_only = tl.sidebar_args(Path("/s/a.json"), "%7", 15, Path("/s/l.json"))
        self.assertEqual(layout_only[-2:], ["--layout-file", "/s/l.json"])

    def test_create_workspace_passes_the_file_to_the_left_pane_respawn(self) -> None:
        fake = FakeTmux()
        tl.create_workspace(tl.Tmux(runner=fake), 120, 35, None, "/w/one", Path("/s/a.json"), 15, None, Path("/c/w.json"))
        (respawn,) = fake.respawn_commands()
        self.assertIn("--workspaces-file /c/w.json", respawn)

    def test_create_workspace_without_a_file_adds_no_flag(self) -> None:
        fake = FakeTmux()
        tl.create_workspace(tl.Tmux(runner=fake), 120, 35, None, "/w/one", Path("/s/a.json"), 15)
        self.assertNotIn("--workspaces-file", " ".join(fake.respawn_commands()))

    def test_ensure_workspace_threads_the_file_into_the_session(self) -> None:
        fake = FakeTmux()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tl, "load_conversations", return_value=[]):
            created = tl.ensure_workspace(
                tl.Tmux(runner=fake), 120, 35, 15, Path(tmp) / "active.json", workspaces_path=Path("/c/w.json")
            )
        self.assertTrue(created)
        self.assertIn("--workspaces-file /c/w.json", " ".join(fake.respawn_commands()))


if __name__ == "__main__":
    unittest.main()
