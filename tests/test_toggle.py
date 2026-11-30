"""toggle_pane unit tests against a stateful fake tmux (panes, windows, user options)."""

from __future__ import annotations

import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_tui import tmux_launcher as tl  # noqa: E402


class FakeTmuxServer:
    """Just enough tmux to exercise toggle_pane: windows, panes, widths, active pane and options.

    ``break-pane`` gives the freed columns to the widest remaining pane (tmux
    does roughly this), and ``join-pane`` takes its width from the target, so
    the window's total width stays consistent the way it does in real tmux.
    """

    def __init__(self, cols: int = 120, rows: int = 35) -> None:
        self.windows: dict[str, int] = {"@0": cols}
        self.window_heights: dict[str, int] = {"@0": rows}
        self.panes: dict[str, dict] = {}
        self.options: dict[str, str] = {}
        self.calls: list[list[str]] = []
        self._next_window = 1
        self.add_pane("%0", "@0", 31, height=rows)
        self.add_pane("%1", "@0", cols - 31 - 31 - 2, active=True, height=rows)
        self.add_pane("%2", "@0", 31, height=rows)
        self.options.update({
            "@agy_win": "@0",
            "@agy_left": "%0",
            "@agy_center": "%1",
            "@agy_right": "%2",
            "@agy_left_w": "31",
            "@agy_right_w": "31",
        })

    def add_pane(self, pane_id: str, window: str, width: int, active: bool = False, height: int = 0,
                 stacked: bool = False) -> None:
        """``stacked`` marks a pane that shares its column with another (the composer under the centre):
        it takes the column's width, and joining or breaking it leaves widths alone."""
        self.panes[pane_id] = {"window": window, "width": width, "active": active, "height": height,
                               "stacked": stacked}

    def add_composer(self, pane_id: str = "%3", height: int = 5) -> None:
        """Add a composer pane stacked under the centre pane, as create_workspace does."""
        self.add_pane(pane_id, "@0", self.panes["%1"]["width"], height=height, stacked=True)
        self.panes["%1"]["height"] -= height + 1
        self.options.update({"@agy_composer": pane_id, "@agy_composer_h": str(height)})

    def window_panes(self, window: str) -> list[str]:
        return sorted(pid for pid, pane in self.panes.items() if pane["window"] == window)

    def widths(self, window: str = "@0") -> dict[str, int]:
        return {pid: self.panes[pid]["width"] for pid in self.window_panes(window)}

    def runner(self, argv: list[str]) -> subprocess.CompletedProcess:
        command = argv[3:]
        self.calls.append(command)
        try:
            stdout = self._dispatch(command)
            self._sync_stacked()
            return subprocess.CompletedProcess(argv, 0, stdout + ("\n" if stdout else ""), "")
        except KeyError as exc:
            return subprocess.CompletedProcess(argv, 1, "", f"invalid option: {exc}")

    def _sync_stacked(self) -> None:
        """A stacked pane in the main window always has the centre's width, as its column does in tmux."""
        if "@agy_center" not in self.options:
            return
        centre = self.options["@agy_center"]
        for pane in self.panes.values():
            if pane["stacked"] and pane["window"] == "@0" and centre in self.panes:
                pane["width"] = self.panes[centre]["width"]

    def _opt(self, args: list[str], flag: str) -> str:
        return args[args.index(flag) + 1]

    def _dispatch(self, command: list[str]) -> str:
        name, args = command[0], command[1:]
        if name == "show-options":
            return self.options[args[-1]]
        if name == "set-option":
            self.options[args[-2]] = args[-1]
            return ""
        if name == "list-panes":
            window = self._opt(args, "-t")
            fmt = self._opt(args, "-F")
            lines = []
            for pid in self.window_panes(window):
                pane = self.panes[pid]
                fields = {"#{pane_id}": pid, "#{pane_width}": str(pane["width"]),
                          "#{pane_active}": "1" if pane["active"] else "0",
                          "#{pane_height}": str(pane["height"])}
                text = fmt
                for key, value in fields.items():
                    text = text.replace(key, value)
                lines.append(text)
            return "\n".join(lines)
        if name == "display-message":
            target = self._opt(args, "-t")
            window = self.panes[target]["window"] if target.startswith("%") else target
            fmt = command[-1]
            if fmt == "#{window_width}":
                return str(self.windows[window])
            if fmt == "#{window_height}":
                return str(self.window_heights[window])
            if fmt == "#{window_id}":
                return window
            if "#{@agy_" in fmt:
                # Like tmux, an unset user option expands to an empty string.
                return re.sub(r"#\{(@agy_\w+)\}", lambda match: self.options.get(match.group(1), ""), fmt)
            raise KeyError(fmt)
        if name == "select-pane":
            target = self._opt(args, "-t")
            window = self.panes[target]["window"]
            for pid in self.window_panes(window):
                self.panes[pid]["active"] = pid == target
            return ""
        if name == "resize-pane":
            self.panes[self._opt(args, "-t")]["width"] = int(self._opt(args, "-x"))
            return ""
        if name == "break-pane":
            source = self._opt(args, "-s")
            old = self.panes[source]["window"]
            width = self.panes[source]["width"]
            new_window = f"@{self._next_window}"
            self._next_window += 1
            self.windows[new_window] = width + 1
            remaining = [pid for pid in self.window_panes(old) if pid != source]
            if self.panes[source]["stacked"]:
                # Its column's other pane (the centre) grows taller, and no width moves.
                centre = self.options["@agy_center"]
                self.panes[centre]["height"] += self.panes[source]["height"] + 1
            elif remaining:
                widest = max(remaining, key=lambda pid: self.panes[pid]["width"])
                self.panes[widest]["width"] += width + 1
            self.panes[source]["window"] = new_window
            self.panes[source]["active"] = False
            return ""
        if name == "join-pane":
            target = self._opt(args, "-t")
            source = self._opt(args, "-s")
            size = int(self._opt(args, "-l"))
            window = self.panes[target]["window"]
            if "-v" in args:
                # Stacked under the target: it keeps the target's width and takes `size` rows from it.
                self.panes[target]["height"] -= size + 1
                self.panes[source]["height"] = size
                self.panes[source]["width"] = self.panes[target]["width"]
            else:
                self.panes[target]["width"] -= size + 1
                self.panes[source]["width"] = size
                self.panes[source]["height"] = self.panes[target]["height"]
            self.panes[source]["window"] = window
            self.panes[source]["active"] = False
            # Drop the hidden window once it is empty, as tmux does.
            for hidden in [w for w in self.windows if w != "@0" and not self.window_panes(w)]:
                del self.windows[hidden]
            return ""
        raise KeyError(name)


class ToggleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = FakeTmuxServer()
        self.tmux = tl.Tmux(runner=self.server.runner)

    def toggle(self, target: str) -> None:
        tl.toggle_pane(self.tmux, target)

    def assert_fills_window(self, window: str = "@0", total: int = 120) -> None:
        widths = self.server.widths(window)
        self.assertEqual(sum(widths.values()) + len(widths) - 1, total, widths)

    def test_collapse_left_gives_the_centre_the_freed_columns(self) -> None:
        self.toggle("left")
        self.assertNotIn("%0", self.server.window_panes("@0"))
        self.assertNotEqual(self.server.panes["%0"]["window"], "@0")
        self.assertEqual(self.server.options["@agy_left_w"], "31")
        self.assertEqual(self.server.widths(), {"%1": 88, "%2": 31})
        self.assert_fills_window()

    def test_collapsing_the_active_pane_moves_focus_to_the_centre_first(self) -> None:
        self.server.panes["%0"]["active"] = True
        self.server.panes["%1"]["active"] = False
        self.toggle("left")
        commands = [c[0] for c in self.server.calls]
        self.assertLess(
            commands.index("select-pane"),
            commands.index("break-pane"),
        )
        self.assertTrue(self.server.panes["%1"]["active"])

    def test_break_keeps_the_main_window_as_the_visible_one(self) -> None:
        self.toggle("left")
        break_call = next(c for c in self.server.calls if c[0] == "break-pane")
        self.assertIn("-d", break_call)
        self.assertNotIn("-t", break_call)  # no -t session: the main window stays put
        self.assertEqual(self.server.options["@agy_win"], "@0")

    def test_expand_restores_the_saved_width_and_focuses_the_centre(self) -> None:
        self.toggle("left")
        self.toggle("left")
        self.assertEqual(self.server.widths(), {"%0": 31, "%1": 56, "%2": 31})
        self.assertTrue(self.server.panes["%1"]["active"])
        join = next(c for c in reversed(self.server.calls) if c[0] == "join-pane")
        self.assertIn("-b", join)
        self.assertEqual(join[join.index("-l") + 1], "31")
        self.assert_fills_window()

    def test_collapse_and_expand_right(self) -> None:
        self.toggle("right")
        self.assertEqual(self.server.widths(), {"%0": 31, "%1": 88})
        self.toggle("right")
        self.assertEqual(self.server.widths(), {"%0": 31, "%1": 56, "%2": 31})
        join = next(c for c in reversed(self.server.calls) if c[0] == "join-pane")
        self.assertNotIn("-b", join)

    def test_both_collapsed_gives_the_centre_the_whole_window(self) -> None:
        self.toggle("left")
        self.toggle("right")
        self.assertEqual(self.server.widths(), {"%1": 120})
        self.assertEqual(self.server.options["@agy_right_w"], "31")

    def test_restore_after_partial_collapse_keeps_the_visible_side(self) -> None:
        self.toggle("right")
        self.toggle("left")
        self.assertEqual(self.server.widths(), {"%1": 120})
        self.toggle("right")
        self.assertEqual(self.server.widths(), {"%2": 31, "%1": 88})
        self.toggle("left")
        self.assertEqual(self.server.widths(), {"%0": 31, "%1": 56, "%2": 31})

    def test_zen_collapses_every_visible_side_pane(self) -> None:
        self.toggle("zen")
        self.assertEqual(self.server.widths(), {"%1": 120})
        self.assertEqual(self.server.options["@agy_left_w"], "31")
        self.assertEqual(self.server.options["@agy_right_w"], "31")

    def test_zen_expands_both_when_both_are_hidden(self) -> None:
        self.toggle("zen")
        self.toggle("zen")
        self.assertEqual(self.server.widths(), {"%0": 31, "%1": 56, "%2": 31})
        self.assert_fills_window()

    def test_zen_with_one_side_visible_collapses_only_that_side(self) -> None:
        self.toggle("right")
        self.toggle("zen")
        self.assertEqual(self.server.widths(), {"%1": 120})
        self.toggle("zen")
        self.assertEqual(self.server.widths(), {"%0": 31, "%1": 56, "%2": 31})

    def test_saved_width_is_clamped_so_the_join_cannot_fail(self) -> None:
        self.toggle("left")
        self.server.options["@agy_left_w"] = "300"  # e.g. saved on a wider terminal
        self.toggle("left")
        widths = self.server.widths()
        self.assertLessEqual(widths["%0"], 120 - 31 - 2 - tl.CENTER_MIN)
        self.assertEqual(widths["%2"], 31)  # the pane that stayed on screen is not squeezed
        self.assertGreaterEqual(widths["%1"], tl.CENTER_MIN)
        self.assert_fills_window()

    def test_both_sides_expand_within_a_narrow_window(self) -> None:
        self.toggle("zen")
        self.server.windows["@0"] = 70
        self.toggle("zen")
        widths = self.server.widths()
        self.assertGreaterEqual(widths["%0"], tl.SIDE_MIN)
        self.assertGreaterEqual(widths["%2"], tl.SIDE_MIN)
        self.assertGreaterEqual(widths["%1"], 1)

    def test_status_bar_follows_the_hidden_panes(self) -> None:
        self.assertEqual(self.server.options.get("status"), None)
        self.toggle("left")
        self.assertEqual(self.server.options["status"], "on")
        self.assertIn("◀ Sidebar", self.server.options["status-left"])
        self.assertIn("[Right »]", self.server.options["status-right"])
        self.toggle("right")
        self.assertIn("Context ▶", self.server.options["status-right"])
        self.toggle("left")
        self.toggle("right")
        self.assertEqual(self.server.options["status"], "off")

    def test_status_hidden_again_when_zen_restores_both(self) -> None:
        self.toggle("zen")
        self.assertEqual(self.server.options["status"], "on")
        self.toggle("zen")
        self.assertEqual(self.server.options["status"], "off")

    def test_unknown_target_is_rejected_before_touching_tmux(self) -> None:
        with self.assertRaises(ValueError):
            self.toggle("middle")
        self.assertEqual(self.server.calls, [])

    def test_missing_workspace_metadata_is_a_clear_error(self) -> None:
        del self.server.options["@agy_win"]
        with self.assertRaises(tl.TmuxError) as ctx:
            self.toggle("left")
        self.assertIn("@agy_win", str(ctx.exception))

    def test_status_text_is_identical_whether_or_not_a_pane_was_ever_hidden(self) -> None:
        self.toggle("left")
        self.toggle("left")
        self.assertEqual(self.server.options["status"], "off")
        self.assertEqual(self.server.options["@agy_left_w"], "31")

    def test_workspace_meta_is_read_with_one_tmux_call(self) -> None:
        meta = tl.read_workspace_meta(self.tmux)
        self.assertEqual(meta, tl.WorkspaceMeta(window="@0", left="%0", center="%1", right="%2", left_w=31, right_w=31))
        self.assertEqual([c[0] for c in self.server.calls], ["display-message"])

    def test_toggle_reads_the_workspace_meta_only_once(self) -> None:
        self.toggle("left")
        reads = [c for c in self.server.calls if c[0] == "display-message" and "#{@agy_win}" in c[-1]]
        self.assertEqual(len(reads), 1)

    def test_sync_collapsed_status_uses_the_meta_it_is_given(self) -> None:
        meta = tl.read_workspace_meta(self.tmux)
        self.server.calls.clear()
        tl.sync_collapsed_status(self.tmux, meta)
        self.assertEqual([c for c in self.server.calls if c[0] == "display-message"], [])
        self.assertEqual(self.server.options["status"], "off")

    def test_an_empty_trailing_option_is_still_reported_by_name(self) -> None:
        self.server.options["@agy_right_w"] = ""
        with self.assertRaises(tl.TmuxError) as ctx:
            tl.read_workspace_meta(self.tmux)
        self.assertIn("@agy_right_w", str(ctx.exception))

    def test_an_empty_leading_option_does_not_shift_the_others(self) -> None:
        self.server.options["@agy_win"] = ""
        with self.assertRaises(tl.TmuxError) as ctx:
            tl.read_workspace_meta(self.tmux)
        self.assertIn("@agy_win", str(ctx.exception))

    def test_toggle_command_points_at_the_socket(self) -> None:
        command = tl.toggle_command("zen", "custom-sock")
        self.assertIn("--toggle-pane zen", command)
        self.assertIn("--tmux-socket custom-sock", command)

    def test_every_toggle_binding_has_a_known_target(self) -> None:
        keys = {key for key, _target in tl.TOGGLE_BINDINGS}
        self.assertTrue({"F2", "M-1", "F3", "M-2", "F4", "M-0", "F5", "M-4",
                         "MouseDown1StatusLeft", "MouseDown1StatusRight"} <= keys)
        self.assertTrue(all(target in ("left", "right", "zen", "composer") for _key, target in tl.TOGGLE_BINDINGS))
        self.assertEqual({key for key, target in tl.TOGGLE_BINDINGS if target == "composer"}, {"F5", "M-4"})

    def test_expanding_a_side_pane_spans_the_full_height(self) -> None:
        self.toggle("left")  # collapse
        self.toggle("left")  # expand
        join = next(c for c in reversed(self.server.calls) if c[0] == "join-pane")
        self.assertIn("-f", join)
        self.assertIn("-h", join)


class ComposerToggleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = FakeTmuxServer()
        self.server.add_composer()
        self.tmux = tl.Tmux(runner=self.server.runner)

    def toggle(self, target: str) -> None:
        tl.toggle_pane(self.tmux, target)

    def test_meta_reports_the_composer_and_its_height(self) -> None:
        meta = tl.read_workspace_meta(self.tmux)
        self.assertEqual(meta.composer, "%3")
        self.assertEqual(meta.composer_h, 5)

    def test_meta_without_composer_options_is_a_three_pane_workspace(self) -> None:
        self.server.options.pop("@agy_composer")
        self.server.options.pop("@agy_composer_h")
        meta = tl.read_workspace_meta(self.tmux)
        self.assertIsNone(meta.composer)
        self.assertEqual(meta.composer_h, tl.COMPOSER_HEIGHT)

    def test_hiding_breaks_the_composer_out_and_remembers_its_height(self) -> None:
        self.toggle("composer")
        self.assertNotIn("%3", self.server.window_panes("@0"))
        self.assertEqual(self.server.options["@agy_composer_h"], "5")
        brk = next(c for c in self.server.calls if c[0] == "break-pane")
        self.assertEqual(brk[brk.index("-s") + 1], "%3")
        self.assertIn("-d", brk)

    def test_showing_joins_it_under_the_centre_without_full_height(self) -> None:
        self.toggle("composer")
        self.toggle("composer")
        join = next(c for c in reversed(self.server.calls) if c[0] == "join-pane")
        self.assertIn("-v", join)
        self.assertNotIn("-f", join)
        self.assertEqual(join[join.index("-t") + 1], "%1")
        self.assertEqual(join[join.index("-l") + 1], "5")
        self.assertIn("%3", self.server.window_panes("@0"))
        self.assertEqual(self.server.panes["%1"]["height"] + self.server.panes["%3"]["height"] + 1, 35)

    def test_showing_clamps_the_height_to_leave_the_centre_room(self) -> None:
        self.toggle("composer")
        self.server.window_heights["@0"] = 6  # min(5, 6 - 4) = 2, raised to the 3-row minimum
        self.toggle("composer")
        join = next(c for c in reversed(self.server.calls) if c[0] == "join-pane")
        self.assertEqual(join[join.index("-l") + 1], str(tl.COMPOSER_MIN_HEIGHT))

    def test_zen_leaves_the_composer_in_the_centre_column(self) -> None:
        self.toggle("zen")
        self.assertIn("%3", self.server.window_panes("@0"))
        self.assertEqual(self.server.panes["%3"]["width"], self.server.panes["%1"]["width"])

    def test_composer_toggle_without_the_option_is_a_clear_error(self) -> None:
        self.server.options.pop("@agy_composer")
        with self.assertRaises(tl.TmuxError) as ctx:
            self.toggle("composer")
        self.assertIn("@agy_composer", str(ctx.exception))

    def test_window_panes_accepts_a_listing_without_height(self) -> None:
        def runner(argv: list[str]) -> subprocess.CompletedProcess:
            return subprocess.CompletedProcess(argv, 0, "%0 31 1\n%1 56 0\n", "")
        panes = tl._window_panes(tl.Tmux(runner=runner), "@0")
        self.assertEqual(panes["%0"], tl.PaneInfo(31, True, 0))
        self.assertEqual(panes["%1"], tl.PaneInfo(56, False, 0))


if __name__ == "__main__":
    unittest.main()
