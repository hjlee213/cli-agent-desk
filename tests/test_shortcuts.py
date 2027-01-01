"""The F1 shortcut help (shortcuts.py): its tabs and what each lists, switching tabs by keys and clicks (also at 30 columns),
the pinned F1-F4 keys, scrolling and narrow widths, the decoding of F1, the F1 binding and the focused pane's tab (a fake tmux
here; the real server is checked in test_tmux_integration), and the Help row of the settings screen. No tmux is started here.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import settings as settings_mod  # noqa: E402
from cli_agent_desk import shortcuts as sc  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk import ui  # noqa: E402
from cli_agent_desk.keys import MouseEvent, tokenize_keys  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def heading_text(tab: str, cols: int = 200) -> str:
    return "\n".join("".join(text for text, _codes in row) for row in sc.tab_rows(tab, cols))


def frame_text(screen: sc.ShortcutsScreen) -> str:
    return "\n".join("".join(text for text, _codes in row) for row in sc.screen_rows(screen))


def click_point(screen: sc.ShortcutsScreen, tab: str) -> tuple[int, int]:
    """A 0-based (column, row) of the popup that lands on ``tab``'s label."""
    for y in range(screen.rows):
        for x in range(screen.cols):
            if screen.tab_at(x, y) == tab:
                return x, y
    raise AssertionError(f"no clickable label for {tab}")


class ListedKeysTests(unittest.TestCase):
    def test_each_tab_lists_its_own_section(self) -> None:
        for tab, heading in ((sc.LEFT, "Conversation list"), (sc.CENTER, "Transcript viewer"),
                             (sc.SELECTORS, "Workspace and Agents pickers"), (sc.RIGHT, "Context pane"),
                             (sc.CLI, "Agent pane")):
            self.assertIn(heading, heading_text(tab), tab)

    def test_the_desk_panes_list_the_desk_keys_and_the_pickers_do_not(self) -> None:
        for tab in (sc.LEFT, sc.CENTER, sc.RIGHT):
            self.assertIn("Every desk pane", heading_text(tab))
            self.assertIn("Settings: layout", heading_text(tab))  # the , key works in every desk pane
        for tab in (sc.SELECTORS, sc.CLI):
            self.assertNotIn("Settings: layout", heading_text(tab))  # the picker and the agent's pane take no , key

    def test_the_agent_pane_lists_only_the_desk_keys_it_has(self) -> None:
        text = heading_text(sc.CLI)
        self.assertNotIn("Every desk pane", text)
        self.assertNotIn("Settings", text)  # , is not taken in the agent's pane
        for key in ("F2  F3  F4", "F6  Alt+3", "Ctrl+B d", "Enter  y"):
            self.assertIn(key, text)

    def test_the_list_tab_lists_the_mouse_actions_that_matter(self) -> None:
        text = heading_text(sc.LEFT)
        for words in ("Double-click", "Click New", "Wheel"):
            self.assertIn(words, text)

    def test_the_selectors_tab_lists_the_picker_and_the_folder_browser(self) -> None:
        text = heading_text(sc.SELECTORS)
        for words in ("Space or Enter toggles", "Click box", "Add the folder on screen", "Tab completes",
                      "Top row: Up, Add this folder, Hidden"):
            self.assertIn(words, text)

    def test_the_pinned_keys_are_the_desk_keys_with_their_labels(self) -> None:
        self.assertEqual([key for key, _label in sc.PINNED_KEYS], ["F1", "F2", "F3", "F4"])

    def test_a_role_opens_its_own_tab_and_an_unknown_one_the_list(self) -> None:
        self.assertEqual(sc.tab_for(sc.LEFT), sc.LEFT)
        self.assertEqual(sc.tab_for(sc.CENTER), sc.CENTER)
        self.assertEqual(sc.tab_for(sc.RIGHT), sc.RIGHT)
        self.assertEqual(sc.tab_for(sc.CLI), sc.CLI)
        self.assertEqual(sc.tab_for(""), sc.LEFT)  # no desk found, or the settings' Help row
        self.assertEqual(sc.tab_for("no-such-pane"), sc.LEFT)

    def test_the_single_key_names_listed_occur_in_the_app_key_handling(self) -> None:
        """A guard against a typo in the lists: each single-key name appears as a literal in app.py's key handling."""
        source = (ROOT / "cli_agent_desk" / "app.py").read_text(encoding="utf-8")
        for key in ("n", "N", "o", "r", "P", "w", "f", "p", "m", ",", "/", "k", "j", "K", "J", "[", "]", "=", "a", "h",
                    "H", "d", "x", "u"):
            self.assertIn(f'"{key}"', source, key)

    def test_the_folder_browser_keys_listed_occur_in_its_key_handling(self) -> None:
        source = (ROOT / "cli_agent_desk" / "folder_browser.py").read_text(encoding="utf-8")
        for key in ('"a"', '"."', '"/"', '"\\t"'):
            self.assertIn(key, source, key)


class TabTests(unittest.TestCase):
    def test_the_popup_opens_on_the_tab_of_the_pane_it_came_from(self) -> None:
        self.assertEqual(sc.ShortcutsScreen(tab=sc.tab_for(sc.RIGHT)).tab, sc.RIGHT)

    def test_the_keys_switch_tabs_and_stop_at_the_ends(self) -> None:
        screen = sc.ShortcutsScreen(tab=sc.LEFT, cols=60, rows=20)
        self.assertFalse(screen.key("left"))  # a tab key does not close the popup
        self.assertEqual(screen.tab, sc.LEFT)
        screen.key("right")
        self.assertEqual(screen.tab, sc.CENTER)
        screen.key("l")
        self.assertEqual(screen.tab, sc.SELECTORS)
        screen.key("\t")
        self.assertEqual(screen.tab, sc.RIGHT)
        screen.key("h")
        self.assertEqual(screen.tab, sc.SELECTORS)
        screen.key("5")
        self.assertEqual(screen.tab, sc.CLI)
        screen.key("9")  # no sixth tab
        self.assertEqual(screen.tab, sc.CLI)
        screen.key("1")
        self.assertEqual(screen.tab, sc.LEFT)
        for _ in range(9):
            screen.key("right")
        self.assertEqual(screen.tab, sc.CLI)

    def test_a_switch_starts_the_new_tab_at_the_top(self) -> None:
        screen = sc.ShortcutsScreen(tab=sc.LEFT, cols=40, rows=10)
        screen.key("down")
        screen.key("down")
        self.assertEqual(screen.offset, 2)
        screen.key("right")
        self.assertEqual(screen.offset, 0)

    def test_every_tab_is_clickable_at_30_columns(self) -> None:
        for cols in (30, 27):  # 27: a 30-column client's 90% popup
            for tab in sc.TAB_ROLES:
                screen = sc.ShortcutsScreen(tab=sc.LEFT, cols=cols, rows=20)
                x, y = click_point(screen, tab)
                self.assertFalse(screen.mouse(MouseEvent(0, x + 1, y + 1, True)), (cols, tab))  # SGR is 1-based
                self.assertEqual(screen.tab, tab, (cols, tab))

    def test_a_click_off_the_tabs_closes_and_the_wheel_only_scrolls(self) -> None:
        screen = sc.ShortcutsScreen(tab=sc.LEFT, cols=60, rows=20)
        self.assertTrue(screen.mouse(MouseEvent(0, 1, 1, True)), "the pinned keys row is not a tab")
        screen = sc.ShortcutsScreen(tab=sc.LEFT, cols=60, rows=20)
        self.assertTrue(screen.mouse(MouseEvent(0, 2, 19, True)), "the footer is not a tab")
        screen = sc.ShortcutsScreen(tab=sc.LEFT, cols=40, rows=10)
        self.assertFalse(screen.mouse(MouseEvent(65, 1, 1, True)))  # wheel down
        self.assertEqual(screen.tab, sc.LEFT)
        self.assertEqual(screen.offset, sc.WHEEL_LINES)

    def test_the_pinned_f1_to_f4_keys_show_on_every_tab_at_every_width(self) -> None:
        for tab in sc.TAB_ROLES:
            for cols in (30, 80):
                text = frame_text(sc.ShortcutsScreen(tab=tab, cols=cols, rows=20))
                for label in ("F1 Help", "F2 List", "F3 Context", "F4 Zen"):
                    self.assertIn(label, text, (tab, cols))


class PopupTests(unittest.TestCase):
    def test_the_popup_closes_on_esc_q_f1_ctrl_c_only(self) -> None:
        for key in ("esc", "q", "f1", "\x03"):
            self.assertTrue(sc.ShortcutsScreen(tab=sc.LEFT).key(key), key)
        for key in ("x", "n", "f2", "up"):
            self.assertFalse(sc.ShortcutsScreen(tab=sc.LEFT).key(key), key)

    def test_arrows_and_the_wheel_scroll_and_stop_at_the_ends(self) -> None:
        screen = sc.ShortcutsScreen(tab=sc.LEFT, cols=40, rows=10)
        self.assertGreater(len(screen.lines()), screen.body_rows())
        screen.key("up")
        self.assertEqual(screen.offset, 0)
        screen.key("down")
        self.assertEqual(screen.offset, 1)
        screen.mouse(MouseEvent(65, 1, 1, True))  # wheel down
        self.assertEqual(screen.offset, 1 + sc.WHEEL_LINES)
        screen.key(" ")  # a page
        self.assertEqual(screen.offset, 1 + sc.WHEEL_LINES + screen.body_rows())
        for _ in range(500):
            screen.key("j")
        self.assertEqual(screen.offset, screen._max_offset())

    def test_a_short_tab_is_not_scrolled(self) -> None:
        screen = sc.ShortcutsScreen(tab=sc.CLI, cols=200, rows=60)
        self.assertEqual(screen._max_offset(), 0)
        self.assertIn("Esc, q, F1 or click: close", frame_text(screen))

    def test_no_line_is_wider_than_a_narrow_popup(self) -> None:
        for tab in sc.TAB_ROLES:
            for cols in (12, 20, 27, 30, 40, 80):
                screen = sc.ShortcutsScreen(tab=tab, cols=cols, rows=12)
                frame = sc.render_shortcuts(screen, cols, 12)
                for line in ui.strip_ansi(frame).split("\n"):
                    self.assertLessEqual(ui.display_width(line), cols, (tab, cols, line))

    def test_a_frame_has_the_rows_asked_for_at_every_tab(self) -> None:
        for tab in sc.TAB_ROLES:
            for cols, rows in ((50, 8), (30, 16), (45, 20)):
                frame = sc.render_shortcuts(sc.ShortcutsScreen(tab=tab, cols=cols, rows=rows), cols, rows)
                self.assertEqual(len(frame.split("\n")), rows, (tab, cols, rows))


class KeyDecodingTests(unittest.TestCase):
    def test_f1_decodes_in_both_the_ss3_and_the_csi_form(self) -> None:
        self.assertEqual(tokenize_keys("\x1bOP"), ["f1"])
        self.assertEqual(tokenize_keys("\x1b[11~"), ["f1"])

    def test_the_other_function_keys_decode_as_before(self) -> None:
        self.assertEqual(tokenize_keys("\x1bOQ\x1bOR\x1bOS\x1b[12~"), ["f2", "f3", "f4", "f2"])


class FocusedPaneRoleTests(unittest.TestCase):
    """focused_pane_role with a fake tmux that answers the display-message queries it makes."""

    def fake(self, focus: str, panes: dict[str, dict[str, str]], complete: bool = True) -> tl.Tmux:
        tmux = tl.Tmux(socket="sock")
        opt = tmux.names.opt
        session = {opt("win"): "@1", opt("left"): "%1", opt("center"): "%2", opt("right"): "%3",
                   opt("left_w"): "31", opt("right_w"): "31"} if complete else {}

        def runner(argv: list[str]) -> subprocess.CompletedProcess:
            target, fmt = argv[argv.index("-t") + 1], argv[-1]
            names = re.findall(r"#\{([^}]+)\}", fmt)
            if target == tmux.names.session:
                values = [focus if name == "pane_id" else session.get(name, "") for name in names]
            else:
                values = [panes.get(target, {}).get(name, "") for name in names]
            return subprocess.CompletedProcess(argv, 0, "\t".join(values) + "\n", "")

        tmux._runner = runner  # the Tmux wrapper takes its runner at construction; the test swaps it for the fake
        return tmux

    def test_each_desk_pane_and_an_agent_pane_have_their_role(self) -> None:
        viewer = {"%2": {tl.Tmux(socket="x").names.opt("role"): tl.VIEWER_ROLE}}
        self.assertEqual(tl.focused_pane_role(self.fake("%1", {})), sc.LEFT)
        self.assertEqual(tl.focused_pane_role(self.fake("%3", {})), sc.RIGHT)
        self.assertEqual(tl.focused_pane_role(self.fake("%2", {})), sc.CLI)
        self.assertEqual(tl.focused_pane_role(self.fake("%2", viewer)), sc.CENTER)
        self.assertEqual(tl.focused_pane_role(self.fake("%9", {})), sc.CLI)  # an agent pane in another window

    def test_no_desk_on_the_server_is_an_error_for_the_caller_to_handle(self) -> None:
        with self.assertRaises(tl.TmuxError):
            tl.focused_pane_role(self.fake("%1", {}, complete=False))


class BindingTests(unittest.TestCase):
    def test_bind_toggles_binds_f1_to_the_shortcut_popup_with_the_socket(self) -> None:
        calls: list[list[str]] = []

        def runner(argv: list[str]) -> subprocess.CompletedProcess:
            calls.append(argv[3:])
            return subprocess.CompletedProcess(argv, 0, "", "")

        tl._bind_toggles(tl.Tmux(runner=runner, socket="desk-sock"))
        f1 = next(call for call in calls if call[:3] == ["bind-key", "-n", "F1"])
        self.assertEqual(f1[3], "display-popup")
        self.assertEqual(f1[f1.index("-w") + 1], "90%")
        self.assertEqual(f1[f1.index("-h") + 1], "90%")
        self.assertIn("--shortcuts", f1[-1])
        self.assertIn("--tmux-socket desk-sock", f1[-1])
        self.assertTrue(any(call[:3] == ["bind-key", "-n", "F2"] for call in calls), "the F2-F4 bindings still go on")


class SettingsHelpRowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config = Path(self._tmp.name)
        self.screen = settings_mod.SettingsScreen(self.config, ("claude", "agy"))

    def feed(self, data: bytes) -> tuple[mock.Mock, str]:
        """Run the settings loop over a pipe holding ``data`` and return the mocked help opener and the frames written."""
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        os.write(write_fd, data)
        os.close(write_fd)
        show = mock.Mock()
        out = io.StringIO()
        with mock.patch.object(settings_mod, "show_shortcuts", show), mock.patch.object(sys, "stdout", out):
            settings_mod._event_loop(read_fd, self.screen)
        return show, out.getvalue()

    def test_the_help_row_comes_after_the_settings_and_shows_a_button(self) -> None:
        lines = ui.strip_ansi(settings_mod.render_settings(self.screen, 40, 30)).split("\n")
        self.assertEqual(len(settings_mod.ITEMS), 12)
        self.assertIn("Help", lines[12])
        self.assertIn("[ Show shortcuts ]", lines[12])

    def test_enter_on_the_help_row_shows_the_list_tab(self) -> None:
        self.screen.cursor = self.screen.help_row()
        show, _frames = self.feed(b"\rq")
        show.assert_called_once()
        self.assertEqual(show.call_args.args[1], sc.LEFT)
        self.assertFalse((self.config / "config.json").exists(), "the Help row changes no setting")

    def test_f1_in_the_settings_screen_shows_the_same_help(self) -> None:
        show, _frames = self.feed(b"\x1bOPq")
        show.assert_called_once()
        self.assertEqual(show.call_args.args[1], sc.LEFT)

    def test_a_click_on_the_help_row_shows_the_help(self) -> None:
        row = self.screen.help_row() + 1  # SGR rows are 1-based
        show, _frames = self.feed(f"\x1b[<0;5;{row}Mq".encode())
        show.assert_called_once()

    def test_the_cursor_can_reach_the_help_row_and_no_further(self) -> None:
        self.screen.move(99)
        self.assertEqual(self.screen.cursor, self.screen.help_row())
        self.screen.change(1)  # the Help row has no value to step
        self.assertFalse((self.config / "config.json").exists())


class FlagTests(unittest.TestCase):
    def test_the_shortcuts_flag_is_hidden_and_parses(self) -> None:
        from cli_agent_desk import __main__ as cli
        parser = cli.build_parser("desk-cli", desk_cli=True)
        self.assertNotIn("--shortcuts", parser.format_help())
        self.assertEqual(parser.parse_args(["--shortcuts"]).shortcuts, "")  # the focused pane decides
        self.assertEqual(parser.parse_args(["--shortcuts", "right"]).shortcuts, "right")


class PopupSizeTests(unittest.TestCase):
    def test_the_popups_are_a_share_of_the_client(self) -> None:
        """tmux refuses a fixed display-popup size larger than the client, so both popups are percentages."""
        self.assertEqual(app_mod.SETTINGS_POPUP_SIZE, ("90%", "90%"))
        self.assertEqual(tl.SHORTCUTS_POPUP_SIZE, ("90%", "90%"))

    def test_the_settings_fit_a_small_client(self) -> None:
        """A 45x20 client gives the settings popup 40x18 (16 rows inside the border): the settings, the Help row and the hint."""
        with tempfile.TemporaryDirectory() as tmp:
            screen = settings_mod.SettingsScreen(Path(tmp), ("claude", "agy"))
            frame = ui.strip_ansi(settings_mod.render_settings(screen, 38, 16)).split("\n")
        self.assertEqual(len(frame), 16)  # twelve settings, the Help row, a blank, the hint, the message: exactly the 16 rows

    def test_every_tab_fits_the_help_inside_the_settings_popup(self) -> None:
        for tab in sc.TAB_ROLES:
            frame = sc.render_shortcuts(sc.ShortcutsScreen(tab=tab, cols=38, rows=16), 38, 16)
            self.assertEqual(len(frame.split("\n")), 16, tab)


if __name__ == "__main__":
    unittest.main()
