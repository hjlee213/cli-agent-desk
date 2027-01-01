"""Centre margins: blank panes beside the centre of the desk-cli workspace.

Unit checks of the width rule and the config and settings rows, and real-tmux checks on a private socket with a
temporary ``TMUX_TMPDIR``: build, gradual shrink and regrow, side collapse, zen, centre restore, restart, focus and
the border styles.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import settings as settings_mod  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk.tmux_launcher import TmuxError  # noqa: E402
from cli_agent_desk.desk import (  # noqa: E402
    DESK_CLI_TMUX,
    LAYOUT_BOTTOM,
    LAYOUT_COLUMNS,
    desk_cli_profile,
    read_settings,
)

MARGIN = 8


class CentreMarginWidthTests(unittest.TestCase):
    def test_full_margin_when_the_centre_keeps_its_columns(self) -> None:
        room = 2 + 2 * MARGIN + tl.CENTRE_KEEP
        self.assertEqual(tl.centre_margin_width(room, MARGIN), MARGIN)

    def test_margin_shrinks_gradually_while_the_centre_keeps_its_columns(self) -> None:
        # one column of room more than the two borders and the centre need gives one more column to each margin side
        self.assertEqual(tl.centre_margin_width(2 + 2 * 1 + tl.CENTRE_KEEP, MARGIN), 1)
        self.assertEqual(tl.centre_margin_width(2 + 2 * 3 + tl.CENTRE_KEEP + 1, MARGIN), 3)
        self.assertEqual(tl.centre_margin_width(2 + 2 * 5 + tl.CENTRE_KEEP, MARGIN), 5)

    def test_no_margin_once_the_centre_would_drop_below_its_keep(self) -> None:
        self.assertEqual(tl.centre_margin_width(2 + tl.CENTRE_KEEP - 1, MARGIN), 0)
        self.assertEqual(tl.centre_margin_width(2 + tl.CENTRE_KEEP + 1, MARGIN), 0)  # one margin column needs two

    def test_zero_setting_is_off(self) -> None:
        self.assertEqual(tl.centre_margin_width(1000, 0), 0)


class CentreMarginConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.config_dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def write(self, data: dict) -> None:
        (self.config_dir / "config.json").write_text(json.dumps(data), encoding="utf-8")

    def test_saved_margin_is_read(self) -> None:
        self.write({"centre_margin": 8})
        self.assertEqual(read_settings(self.config_dir).centre_margin, 8)

    def test_zero_is_read_as_zero(self) -> None:
        self.write({"centre_margin": 0})
        self.assertEqual(read_settings(self.config_dir).centre_margin, 0)

    def test_wrong_values_read_as_missing(self) -> None:
        for bad in (-1, 2.5, "8", True):
            with self.subTest(value=bad):
                self.write({"centre_margin": bad})
                self.assertIsNone(read_settings(self.config_dir).centre_margin)

    def test_settings_row_cycles_the_options(self) -> None:
        self.assertIn(("centre_margin", "Centre margin"), settings_mod.ITEMS)
        self.assertEqual(settings_mod._options("centre_margin", ()), (0, 4, 8, 12, 16, 24))
        self.assertEqual(settings_mod.value_text("centre_margin", 0), "off")
        self.assertEqual(settings_mod.value_text("centre_margin", 8), "8 cols")

    def test_settings_row_shows_the_saved_value(self) -> None:
        self.write({"centre_margin": 12})
        self.assertEqual(settings_mod.current_values(self.config_dir, ("claude",))["centre_margin"], 12)
        self.write({})
        self.assertEqual(settings_mod.current_values(self.config_dir, ("claude",))["centre_margin"], 0)


class DeskMarginTmux:
    """Shared fixture of the real-tmux checks: a desk with margins in ``self.layout`` on a private socket."""

    layout = LAYOUT_COLUMNS
    start_width = 300

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": self._tmp.name})
        self._env.start()
        self.socket = f"desk-cli-margin-{os.getpid()}-{self.layout}"
        self.tmux = tl.Tmux(socket=self.socket, names=DESK_CLI_TMUX)
        self.profile = desk_cli_profile(which=lambda name: "/bin/x", layout=self.layout)
        self.layout_path = Path(self._tmp.name) / "layout.json"
        self.state = Path(self._tmp.name) / "active.json"
        stubs = [
            mock.patch.object(tl, "pane_shell_command", side_effect=lambda args, **kw: "sleep 300"),
            mock.patch.object(tl, "load_conversations", return_value=[]),
        ]
        for stub in stubs:
            stub.start()
            self.addCleanup(stub.stop)
        self.panes = tl.create_workspace(self.tmux, self.start_width, 35, None, str(Path.home()), self.state, 15,
                                         self.layout_path, profile=self.profile, viewer=True, centre_margin=MARGIN)
        self.main = self.tmux.run("display-message", "-p", "-t", self.panes.center, "#{window_id}")

    def tearDown(self) -> None:
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True, check=False)
        self._env.stop()
        self._tmp.cleanup()

    # ----- helpers ---------------------------------------------------------

    def geometry(self) -> dict[str, tuple[int, int, int, int]]:
        """Pane id -> (left, top, width, height) for every pane of the main window."""
        out = self.tmux.run("list-panes", "-t", self.main, "-F", "#{pane_id} #{pane_left} #{pane_top} #{pane_width} #{pane_height}")
        return {pane: tuple(int(value) for value in rest) for pane, *rest in (line.split() for line in out.splitlines())}

    def margins(self) -> dict[str, str]:
        return tl._margin_panes(self.tmux, self.main)

    def session_margins(self) -> list[str]:
        """Every live margin pane of the session, in whatever window it is."""
        return [pane.pane_id for pane in tl._session_panes(self.tmux) if pane.margin and not pane.dead]

    def top_row(self) -> list[str]:
        """Pane ids of the main window's top row (every pane in columns), left to right."""
        geo = self.geometry()
        strip = geo.get(self.panes.right)
        limit = strip[1] if strip and self.layout == LAYOUT_BOTTOM else None
        return sorted((pane for pane, place in geo.items() if limit is None or place[1] < limit),
                      key=lambda pane: geo[pane][0])

    def window_option(self, name: str) -> str:
        """A window option of the desk's window; empty when it is not set."""
        try:
            return self.tmux.run("show-options", "-w", "-v", "-t", tl.read_workspace_meta(self.tmux).window, name)
        except TmuxError:
            return ""

    def separator_on(self) -> bool:
        return self.window_option("pane-border-status") == "top"

    def resize_window(self, width: int) -> None:
        self.tmux.run("resize-window", "-t", self.main, "-x", str(width), "-y", "35")
        tl.apply_saved_tmux_widths(self.tmux, self.layout_path)

    def style(self, option: str) -> str:
        return self.tmux.run("show-options", "-w", "-v", "-t", DESK_CLI_TMUX.session, option)

    def keep_an_agent_pane(self) -> None:
        """Add a pane in a window of its own, as a hidden agent's is, so the session survives stopping the desk."""
        self.tmux.run("new-window", "-d", "-t", DESK_CLI_TMUX.session, "sleep 300")

    def displayed_style(self, pane: str, option: str) -> str:
        """The border style tmux shows for the border owned by ``pane``."""
        return self.tmux.run("display-message", "-p", "-t", pane, "#{E:" + option + "}")


class ColumnsCentreMarginTests(DeskMarginTmux, unittest.TestCase):
    layout = LAYOUT_COLUMNS

    def expected(self, window_w: int) -> tuple[int, int, int, int]:
        """(margin, sidebar, centre, context) the desk must show at this window width."""
        left, _centre, right = tl.layout_widths(window_w)
        room = window_w - left - right - 2
        margin = tl.centre_margin_width(room, MARGIN)
        centre = room - 2 * margin - (2 if margin else 0)
        return margin, left, centre, right

    def test_margins_flank_the_centre_in_the_order_of_the_row(self) -> None:
        margin, left_w, centre_w, right_w = self.expected(self.start_width)
        self.assertEqual(margin, MARGIN)
        ml, mr = self.margins()["left"], self.margins()["right"]
        geo = self.geometry()
        self.assertEqual(geo[ml][2], MARGIN)
        self.assertEqual(geo[mr][2], MARGIN)
        self.assertEqual(self.top_row(), [self.panes.left, ml, self.panes.center, mr, self.panes.right])
        self.assertEqual(geo[self.panes.left][2], left_w)
        self.assertEqual(geo[self.panes.center][2], centre_w)
        self.assertEqual(geo[self.panes.right][2], right_w)

    def test_margin_panes_have_their_own_role_and_are_no_conversation(self) -> None:
        panes = {pane.pane_id: pane for pane in tl._session_panes(self.tmux)}
        margin_ids = set(self.margins().values())
        for pane_id in margin_ids:
            self.assertTrue(panes[pane_id].margin)
            self.assertFalse(panes[pane_id].viewer)
            self.assertEqual(panes[pane_id].conv_id, "")
        running = {pane.pane_id for pane in tl.running_agent_panes(self.tmux)}
        self.assertFalse(margin_ids & running)

    def test_margin_panes_draw_nothing(self) -> None:
        for pane_id in self.margins().values():
            self.assertEqual(self.tmux.run("capture-pane", "-p", "-t", pane_id).strip(), "")
            self.assertEqual(self.tmux.run("display-message", "-p", "-t", pane_id, "#{pane_dead}"), "0")

    def test_border_styles_hide_only_the_two_borders_beside_the_centre(self) -> None:
        self.assertIn("fg=default#,hidden", self.style("pane-border-style"))
        self.assertIn("fg=default#,hidden", self.style("pane-active-border-style"))
        ml, mr = self.margins()["left"], self.margins()["right"]
        # a border cell takes the style of the pane that owns it: the pane on its left (or the active pane)
        self.assertEqual(self.displayed_style(self.panes.left, "pane-border-style"), "fg=brightblack")
        self.assertEqual(self.displayed_style(ml, "pane-border-style"), "fg=default,hidden")
        self.assertEqual(self.displayed_style(self.panes.center, "pane-border-style"), "fg=default,hidden")
        self.assertEqual(self.displayed_style(mr, "pane-border-style"), "fg=brightblack")

    def test_margin_off_restores_the_plain_border_styles(self) -> None:
        tl.set_centre_margin(self.tmux, 0, self.layout_path)
        self.assertEqual(self.margins(), {})
        self.assertEqual(self.style("pane-border-style"), "fg=brightblack")
        self.assertNotIn("#{", self.style("pane-active-border-style"))
        self.assertEqual(tl._session_option(self.tmux, DESK_CLI_TMUX.opt("margin_on")), "")

    def test_setting_a_margin_on_a_running_desk_makes_the_margins(self) -> None:
        tl.set_centre_margin(self.tmux, 0, self.layout_path)
        self.assertEqual(self.margins(), {})
        tl.set_centre_margin(self.tmux, 12, self.layout_path)
        left, _centre, right = tl.layout_widths(self.start_width)
        self.assertEqual(self.geometry()[self.margins()["left"]][2], tl.centre_margin_width(self.start_width - left - right - 2, 12))
        self.assertEqual(self.geometry()[self.margins()["left"]][2], 12)

    # ----- window resize: gradual shrink and regrow -----------------------------

    def test_margins_shrink_gradually_then_the_centre_and_grow_back(self) -> None:
        widths = [300, 260, 240, 220, 200, 180, 160, 140, 120, 100]
        seen = []
        for width in widths:
            self.resize_window(width)
            margin, left_w, centre_w, right_w = self.expected(width)
            geo = self.geometry()
            shown = self.margins()
            seen.append(margin)
            if margin:
                self.assertEqual(sorted(shown), ["left", "right"], width)
                self.assertEqual(geo[shown["left"]][2], margin, width)
                self.assertEqual(geo[shown["right"]][2], margin, width)
                self.assertGreaterEqual(geo[self.panes.center][2], tl.CENTRE_KEEP, width)
            else:
                self.assertEqual(shown, {}, width)
            self.assertEqual(geo[self.panes.left][2], left_w, width)
            self.assertEqual(geo[self.panes.center][2], centre_w, width)
            self.assertEqual(geo[self.panes.right][2], right_w, width)
        self.assertTrue(any(0 < margin < MARGIN for margin in seen), seen)  # the margins do shrink step by step
        self.assertEqual(seen[-1], 0)
        self.resize_window(self.start_width)  # regrow: the margins come back to their setting
        self.assertEqual(sorted(self.margins()), ["left", "right"])
        self.assertEqual(self.geometry()[self.margins()["left"]][2], MARGIN)

    def test_alt_resize_of_a_side_keeps_the_margins_at_their_width(self) -> None:
        before = self.geometry()[self.panes.left][2]
        self.tmux.resize_pane(self.panes.left, "R", 3)
        tl.save_current_tmux_widths(self.tmux, self.layout_path)
        tl.refit_centre_margins(self.tmux, self.layout_path)
        geo = self.geometry()
        self.assertEqual(geo[self.panes.left][2], before + 3)
        self.assertEqual(geo[self.margins()["left"]][2], MARGIN)
        self.assertEqual(geo[self.margins()["right"]][2], MARGIN)
        self.assertEqual(tl._session_option(self.tmux, DESK_CLI_TMUX.opt("left_w")), str(before + 3))

    def test_conversation_switch_keeps_the_margins_and_the_borders_beside_the_new_centre(self) -> None:
        hidden = self.tmux.run("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", DESK_CLI_TMUX.session, "sleep 300")
        bridge = SimpleNamespace(tmux=self.tmux, viewer=True)
        tl.TmuxBridge._swap_into_centre(bridge, hidden, tl.read_workspace_meta(self.tmux).center)
        self.assertEqual(tl.read_workspace_meta(self.tmux).center, hidden)
        self.assertEqual(self.top_row(), [self.panes.left, self.margins()["left"], hidden, self.margins()["right"], self.panes.right])
        self.assertEqual(self.displayed_style(self.margins()["left"], "pane-border-style"), "fg=default,hidden")
        self.assertEqual(self.displayed_style(hidden, "pane-border-style"), "fg=default,hidden")

    def test_saved_side_widths_survive_a_window_resize(self) -> None:
        self.tmux.run("resize-pane", "-t", self.panes.left, "-x", "30")
        tl.save_current_tmux_widths(self.tmux, self.layout_path)
        tl.refit_centre_margins(self.tmux, self.layout_path)
        self.resize_window(200)
        self.assertEqual(self.geometry()[self.panes.left][2], 30)
        self.resize_window(self.start_width)
        self.assertEqual(self.geometry()[self.panes.left][2], 30)
        self.assertEqual(self.geometry()[self.margins()["left"]][2], MARGIN)

    # ----- collapse, zen, centre restore, restart, focus -----------------------

    def test_collapsed_side_joins_back_beside_its_margin(self) -> None:
        before = self.top_row()
        tl.toggle_pane(self.tmux, "left")
        self.assertNotIn(self.panes.left, self.top_row())
        tl.toggle_pane(self.tmux, "left")
        self.assertEqual(self.top_row(), before)

    def test_zen_hides_both_sides_and_keeps_the_margins(self) -> None:
        tl.toggle_pane(self.tmux, "zen")
        self.assertEqual(sorted(self.margins()), ["left", "right"])
        self.assertEqual(self.top_row(), [self.margins()["left"], self.panes.center, self.margins()["right"]])
        tl.toggle_pane(self.tmux, "zen")
        self.assertEqual(self.top_row(), [self.panes.left, self.margins()["left"], self.panes.center,
                                          self.margins()["right"], self.panes.right])

    def test_centre_restored_between_the_margins(self) -> None:
        self.tmux.run("kill-pane", "-t", self.panes.center)
        self.assertTrue(tl.restore_centre(self.tmux, "sleep 300", self.layout_path))
        viewer = tl.read_workspace_meta(self.tmux).center
        self.assertEqual(self.top_row(), [self.panes.left, self.margins()["left"], viewer, self.margins()["right"], self.panes.right])
        self.assertEqual(self.geometry()[self.margins()["left"]][2], MARGIN)

    def test_restart_keeps_the_margins_of_the_saved_setting(self) -> None:
        self.keep_an_agent_pane()
        tl.stop_desk_panes(self.tmux)
        self.assertEqual(self.session_margins(), [])
        tl.ensure_workspace(self.tmux, self.start_width, 35, 15, self.state, layout_path=self.layout_path,
                            profile=self.profile, centre_margin=MARGIN)
        self.main = tl.read_workspace_meta(self.tmux).window  # the desk is built in a new window
        self.assertEqual(sorted(self.margins()), ["left", "right"])
        self.assertEqual(self.geometry()[self.margins()["left"]][2], MARGIN)

    def test_a_lost_side_pane_is_restored_beside_its_margin(self) -> None:
        self.tmux.run("kill-pane", "-t", self.panes.left)
        tl.ensure_workspace(self.tmux, self.start_width, 35, 15, self.state, layout_path=self.layout_path,
                            profile=self.profile, centre_margin=MARGIN)
        side = tl.read_workspace_meta(self.tmux).left
        self.assertEqual(self.top_row()[:2], [side, self.margins()["left"]])
        self.assertEqual(self.geometry()[self.margins()["right"]][2], MARGIN)

    def test_stop_desk_panes_takes_the_margins_with_it(self) -> None:
        self.keep_an_agent_pane()
        tl.stop_desk_panes(self.tmux)
        self.assertEqual(self.session_margins(), [])

    def test_focus_from_the_sidebar_passes_the_left_margin_to_the_centre(self) -> None:
        self.tmux.run("select-pane", "-t", self.panes.left)
        self.tmux.run("select-pane", "-t", self.margins()["left"])
        self.assertEqual(self.tmux.run("display-message", "-p", "-t", DESK_CLI_TMUX.session, "#{pane_id}"), self.panes.center)

    def test_focus_from_the_centre_passes_the_left_margin_on_to_the_sidebar(self) -> None:
        self.tmux.run("select-pane", "-t", self.panes.center)
        self.tmux.run("select-pane", "-t", self.margins()["left"])
        self.assertEqual(self.tmux.run("display-message", "-p", "-t", DESK_CLI_TMUX.session, "#{pane_id}"), self.panes.left)

    def test_focus_from_the_context_pane_passes_the_right_margin_to_the_centre(self) -> None:
        self.tmux.run("select-pane", "-t", self.panes.right)
        self.tmux.run("select-pane", "-t", self.margins()["right"])
        self.assertEqual(self.tmux.run("display-message", "-p", "-t", DESK_CLI_TMUX.session, "#{pane_id}"), self.panes.center)


class MouseMarginFocusTests:
    """Real SGR mouse clicks sent into an outer client that is attached to the desk, as a terminal would send them."""

    def attach_outer(self) -> None:
        self.outer = f"{self.socket}-outer"
        self.addCleanup(subprocess.run, ["tmux", "-L", self.outer, "kill-server"], capture_output=True, check=False)
        subprocess.run(["tmux", "-L", self.outer, "-f", "/dev/null", "new-session", "-d", "-s", "o",
                        "-x", str(self.start_width), "-y", "40",
                        f"env -u TMUX tmux -L {self.socket} attach -t {DESK_CLI_TMUX.session}"],
                       capture_output=True, check=True)
        time.sleep(0.8)

    def click(self, col: int, row: int) -> None:
        for kind in ("M", "m"):  # press, then release
            subprocess.run(["tmux", "-L", self.outer, "send-keys", "-t", "o", "-l", f"\x1b[<0;{col + 1};{row + 1}{kind}"],
                           capture_output=True, check=True)
        time.sleep(0.5)

    def active(self) -> str:
        return self.tmux.run("display-message", "-p", "-t", DESK_CLI_TMUX.session, "#{pane_id}")

    def test_a_click_on_either_margin_focuses_the_centre_from_any_pane(self) -> None:
        self.attach_outer()
        geo = self.geometry()
        margins = self.margins()
        for start in (self.panes.center, self.panes.left, self.panes.right):
            for margin in (margins["left"], margins["right"]):
                self.tmux.run("select-pane", "-t", start)
                time.sleep(0.3)
                self.click(geo[margin][0] + 2, 10)
                self.assertEqual(self.active(), self.panes.center, (start, margin))

    def test_a_click_on_the_sidebar_still_focuses_the_sidebar(self) -> None:
        self.attach_outer()
        self.tmux.run("select-pane", "-t", self.panes.center)
        time.sleep(0.3)
        self.click(5, 10)
        self.assertEqual(self.active(), self.panes.left)


class ColumnsMouseMarginTests(MouseMarginFocusTests, DeskMarginTmux, unittest.TestCase):
    layout = LAYOUT_COLUMNS


class BottomMouseMarginTests(MouseMarginFocusTests, DeskMarginTmux, unittest.TestCase):
    layout = LAYOUT_BOTTOM


class BottomCentreMarginTests(DeskMarginTmux, unittest.TestCase):
    layout = LAYOUT_BOTTOM

    def test_the_separator_is_the_strips_title_row_while_margins_show(self) -> None:
        self.assertTrue(self.separator_on())
        geo = self.geometry()
        strip_top, strip_h = geo[self.panes.right][1], geo[self.panes.right][3]
        self.assertEqual((strip_h, strip_top + strip_h), (1, 35))  # the strip keeps its height, at the window's foot
        self.assertEqual(geo[self.panes.center][1], 1)  # the top panes lose their first row to the title
        self.assertEqual(geo[self.panes.center][1] + geo[self.panes.center][3], strip_top - 1)  # the separator title row
        self.assertEqual(geo[self.margins()["right"]][3], geo[self.panes.center][3])
        self.assertEqual(self.displayed_style(self.margins()["right"], "pane-border-style"), "fg=default,hidden")

    def test_the_separator_goes_while_the_strip_is_collapsed_and_comes_back(self) -> None:
        tl.toggle_pane(self.tmux, "zen")
        self.assertFalse(self.separator_on())
        self.assertEqual(sorted(self.margins()), ["left", "right"])
        tl.toggle_pane(self.tmux, "zen")
        self.assertTrue(self.separator_on())
        self.assertEqual(self.geometry()[self.panes.center][1], 1)

    def test_the_separator_goes_when_the_margins_shrink_away_and_comes_back(self) -> None:
        self.resize_window(120)
        self.assertEqual(self.margins(), {})
        self.assertFalse(self.separator_on())
        self.assertEqual(self.geometry()[self.panes.center][1], 0)
        self.resize_window(self.start_width)
        self.assertTrue(self.separator_on())

    def test_turning_the_margin_off_turns_the_separator_off(self) -> None:
        tl.set_centre_margin(self.tmux, 0, self.layout_path)
        self.assertFalse(self.separator_on())
        self.assertEqual(self.geometry()[self.panes.center][1], 0)
        tl.set_centre_margin(self.tmux, MARGIN, self.layout_path)
        self.assertTrue(self.separator_on())

    def test_restart_brings_the_separator_back(self) -> None:
        self.tmux.run("new-window", "-d", "-t", DESK_CLI_TMUX.session, "sleep 300")  # a session that outlives the desk
        tl.stop_desk_panes(self.tmux)
        tl.ensure_workspace(self.tmux, self.start_width, 35, 15, self.state, layout_path=self.layout_path,
                            profile=self.profile, centre_margin=MARGIN)
        meta = tl.read_workspace_meta(self.tmux)
        self.main = meta.window  # the desk is built in a new window
        self.assertTrue(self.separator_on())
        self.assertEqual(self.geometry()[meta.right][3], 1)

    def test_margins_sit_in_the_top_row_and_the_strip_keeps_the_full_width(self) -> None:
        geo = self.geometry()
        ml, mr = self.margins()["left"], self.margins()["right"]
        self.assertEqual(self.top_row(), [self.panes.left, ml, self.panes.center, mr])
        self.assertEqual(geo[self.panes.right][2], self.start_width)
        self.assertEqual(geo[ml][2], MARGIN)
        self.assertEqual(geo[mr][2], MARGIN)

    def test_margins_go_when_the_window_is_narrow_and_come_back(self) -> None:
        self.resize_window(120)
        self.assertEqual(self.margins(), {})
        self.resize_window(self.start_width)
        self.assertEqual(sorted(self.margins()), ["left", "right"])


class ColumnsTitleRowTests(DeskMarginTmux, unittest.TestCase):
    layout = LAYOUT_COLUMNS

    def test_columns_never_take_a_title_row(self) -> None:
        self.assertEqual(self.window_option("pane-border-status"), "")
        self.assertEqual({place[1] for place in self.geometry().values()}, {0})

if __name__ == "__main__":
    unittest.main()
