"""The folder browser that adds workspaces: the folder listing, keys, mouse and touch, the typed path, the drawing of
the popup, the ``--folder-browser`` flag and the tmux popup that opens it. The popup test runs ``desk-cli
--folder-browser`` in a real tmux popup on a private socket, with a pty standing in for the terminal.
"""

from __future__ import annotations

import fcntl
import contextlib
import functools
import io
import json
import os
import pty
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import __main__ as cli  # noqa: E402
from cli_agent_desk import desk as desk_mod  # noqa: E402
from cli_agent_desk import folder_browser as fb  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk import ui  # noqa: E402
from cli_agent_desk.keys import MouseEvent  # noqa: E402
from cli_agent_desk.providers import get_provider  # noqa: E402
from cli_agent_desk.workspace_store import WorkspacePrefs, read_workspace_prefs, write_workspace_prefs  # noqa: E402
from helpers import skip_state_migration  # noqa: E402

setUpModule = skip_state_migration
WRAPPER = Path(__file__).resolve().parent.parent / "bin" / "desk-cli"
WHEEL_UP = 64
WHEEL_DOWN = 65
CJK_NAME = "가나다라마바사아자차카타파하-매우-긴-한글-폴더-이름-테스트"


def which_all(name: str) -> str | None:
    return f"/usr/bin/{name}"


def click(screen: fb.FolderBrowser, x: int, y: int) -> str | None:
    """A left press at 0-based column ``x`` and row ``y``, as the terminal reports it (1-based)."""
    return screen.mouse(MouseEvent(0, x + 1, y + 1, True))


def wheel(screen: fb.FolderBrowser, button: int) -> None:
    screen.mouse(MouseEvent(button, 1, 1, True))


class FolderTreeTests(unittest.TestCase):
    """A temporary HOME with a small folder tree and its workspaces.json."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)
        self.home = os.path.join(self.root, "home")
        for name in ("Project/alpha", "Project/beta", "Project/.hidden", "Project/gamma/deep", "Project/" + CJK_NAME):
            os.makedirs(os.path.join(self.home, name))
        Path(self.home, "Project", "notes.txt").write_text("not a folder", encoding="utf-8")
        self.prefs = Path(self.root) / "workspaces.json"
        env = mock.patch.dict(os.environ, {"HOME": self.home})
        env.start()
        self.addCleanup(env.stop)

    def project(self, *parts: str) -> str:
        return os.path.join(self.home, "Project", *parts)

    def browser(self, start: str | None = None) -> fb.FolderBrowser:
        screen = fb.open_browser(self.prefs, start)
        screen.resize(60, 20)
        return screen

    def press(self, screen: fb.FolderBrowser, *keys: str) -> list[str | None]:
        return [screen.key(key) for key in keys]

    def labels(self, screen: fb.FolderBrowser) -> list[str]:
        return [entry.label for entry in screen.entries()]


class ListFoldersTests(FolderTreeTests):
    def test_only_folders_in_name_order_and_dotted_ones_left_out(self) -> None:
        folders, error = fb.list_folders(self.project(), show_hidden=False)
        self.assertEqual(error, "")
        self.assertEqual([entry.label for entry in folders], ["alpha", "beta", "gamma", CJK_NAME])  # code point order: Hangul last

    def test_dotted_folders_appear_when_asked(self) -> None:
        labels = [entry.label for entry in fb.list_folders(self.project(), show_hidden=True)[0]]
        self.assertIn(".hidden", labels)

    def test_an_unreadable_folder_gives_the_error_text(self) -> None:
        with mock.patch.object(fb.os, "scandir", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(fb.list_folders(self.project(), False), ([], "Permission denied"))

    def test_a_missing_folder_gives_an_error_not_an_exception(self) -> None:
        folders, error = fb.list_folders(self.project("nope"), False)
        self.assertEqual(folders, [])
        self.assertTrue(error)

    def test_symlinks_to_folders_count_and_broken_ones_do_not(self) -> None:
        os.symlink(self.project("alpha"), self.project("to-alpha"))
        os.symlink(self.project("missing"), self.project("dangling"))
        labels = [entry.label for entry in fb.list_folders(self.project(), False)[0]]
        self.assertIn("to-alpha", labels)
        self.assertNotIn("dangling", labels)

    def test_a_name_that_is_not_utf8_is_left_out(self) -> None:
        try:
            os.mkdir(os.path.join(os.fsencode(self.project()), b"bad-\xff-name"))
        except OSError:
            self.skipTest("this file system refuses non-UTF-8 names")
        labels = [entry.label for entry in fb.list_folders(self.project(), False)[0]]
        self.assertFalse(any("bad-" in label for label in labels))


class OpenAtTests(FolderTreeTests):
    def test_starts_at_the_selected_workspace_when_it_is_a_folder(self) -> None:
        self.assertEqual(self.browser(self.project("gamma")).path, self.project("gamma"))

    def test_starts_at_home_for_all_a_missing_folder_or_no_start(self) -> None:
        for start in ("ALL", self.project("missing"), "", None):
            with self.subTest(start=start):
                self.assertEqual(self.browser(start).path, self.home)

    def test_an_unreadable_start_falls_back_to_home(self) -> None:
        real = fb.list_folders

        def refuse_start(path: str, show_hidden: bool):
            return ([], "Permission denied") if path == self.project("gamma") else real(path, show_hidden)

        with mock.patch.object(fb, "list_folders", side_effect=refuse_start):
            self.assertEqual(self.browser(self.project("gamma")).path, self.home)


class NavigationTests(FolderTreeTests):
    def test_the_parent_row_comes_first_and_the_root_has_none(self) -> None:
        screen = self.browser(self.project())
        self.assertTrue(screen.entries()[0].parent)
        root = fb.FolderBrowser(workspaces_path=self.prefs, path=os.path.abspath(os.sep))  # not listed: the root may be unreadable
        self.assertEqual(root.entries(), [])
        self.assertIsNone(self.press(root, "h")[0])
        self.assertEqual(root.message, "already at the top")

    def test_arrows_move_enter_opens_and_left_goes_back_to_the_same_folder(self) -> None:
        screen = self.browser(self.project())
        self.press(screen, "down")
        self.assertEqual(screen.cursor, 1)
        self.press(screen, "\r")
        self.assertEqual(screen.path, self.project("alpha"))
        self.press(screen, "left")
        self.assertEqual(screen.path, self.project())
        self.assertEqual(screen.entries()[screen.cursor].path, self.project("alpha"))

    def test_enter_on_the_parent_row_and_backspace_go_up(self) -> None:
        screen = self.browser(self.project("gamma"))
        self.press(screen, "\r")  # the cursor starts on the parent row
        self.assertEqual(screen.path, self.project())
        screen = self.browser(self.project("gamma"))
        self.press(screen, "\x7f")
        self.assertEqual(screen.path, self.project())

    def test_the_hidden_toggle_shows_dotted_folders_and_changes_its_label(self) -> None:
        screen = self.browser(self.project())
        self.assertNotIn(".hidden", self.labels(screen))
        self.press(screen, ".")
        self.assertIn(".hidden", self.labels(screen))
        self.assertIn("[ Hidden: on ]", [label for _a, label, _s, _e in screen.buttons()])

    def test_the_cursor_follows_the_keys_through_a_long_list(self) -> None:
        for index in range(40):
            os.makedirs(self.project("many", f"f{index:02d}"))
        screen = self.browser(self.project("many"))
        self.press(screen, *["down"] * 30)
        self.assertEqual(screen.cursor, 30)
        self.assertLessEqual(screen.offset, 30)
        self.assertLess(30, screen.offset + screen.list_height())


class AddTests(FolderTreeTests):
    def test_a_adds_the_folder_as_add_workspace_does(self) -> None:
        screen = self.browser(self.project("alpha"))
        self.assertEqual(self.press(screen, "a"), [fb.RESULT_ADDED])
        self.assertEqual(read_workspace_prefs(self.prefs).added, (self.project("alpha"),))

    def test_adding_twice_keeps_one_entry_and_other_saved_paths(self) -> None:
        write_workspace_prefs(WorkspacePrefs(added=("/kept",)), self.prefs)
        screen = self.browser(self.project("alpha"))
        self.press(screen, "a")
        self.press(screen, "a")
        self.assertEqual(read_workspace_prefs(self.prefs).added, ("/kept", self.project("alpha")))

    def test_adding_a_hidden_folder_unhides_it(self) -> None:
        write_workspace_prefs(WorkspacePrefs(hidden=(self.project("alpha"),)), self.prefs)
        self.press(self.browser(self.project("alpha")), "a")
        self.assertEqual(read_workspace_prefs(self.prefs).hidden, ())

    def test_a_save_error_keeps_the_browser_open_with_a_message(self) -> None:
        screen = self.browser(self.project("alpha"))
        with mock.patch.object(fb, "write_workspace_prefs", side_effect=OSError(28, "No space left")):
            self.assertIsNone(screen.key("a"))
        self.assertIn("could not save", screen.message)

    def test_esc_q_and_ctrl_c_close_without_saving(self) -> None:
        for key in ("esc", "q", "\x03"):
            with self.subTest(key=key):
                self.assertEqual(self.browser(self.project()).key(key), fb.RESULT_CANCELLED)
        self.assertFalse(self.prefs.exists())


class TypedPathTests(FolderTreeTests):
    def test_slash_then_a_typed_folder_and_enter_goes_there(self) -> None:
        screen = self.browser(self.project())
        self.press(screen, "/")
        self.assertTrue(screen.typing)
        self.assertEqual(screen.text, self.project() + os.sep)
        self.press(screen, "\x15", *self.project("gamma"), "\r")
        self.assertEqual(screen.path, self.project("gamma"))
        self.assertFalse(screen.typing)

    def test_enter_on_a_path_that_is_not_a_folder_stays_in_typing(self) -> None:
        screen = self.browser(self.project())
        self.press(screen, "/", "\x15", *self.project("notes.txt"), "\r")
        self.assertTrue(screen.typing)
        self.assertEqual(screen.path, self.project())
        self.assertTrue(screen.message.startswith("not a folder"))

    def test_tab_completes_a_unique_name(self) -> None:
        screen = self.browser(self.project())
        self.press(screen, "/", "\x15", *self.project("be"), "\t")
        self.assertEqual(screen.text, self.project("beta") + os.sep)

    def test_tab_with_several_matches_leaves_the_text_and_lists_them(self) -> None:
        screen = self.browser(self.project())
        self.press(screen, "/", "\t")  # every folder of Project matches the empty name
        self.assertEqual(screen.text, self.project() + os.sep)
        self.assertTrue(screen.message.startswith("4 matches"), screen.message)

    def test_esc_in_typing_clears_the_text_and_keeps_the_browser_open(self) -> None:
        screen = self.browser(self.project())
        self.press(screen, "/", "x", "esc")
        self.assertFalse(screen.typing)
        self.assertEqual(screen.text, "")
        self.assertEqual(screen.path, self.project())

    def test_letters_that_are_keys_elsewhere_are_typed_while_typing(self) -> None:
        screen = self.browser(self.project())
        self.press(screen, "/", "q", "a", ".")
        self.assertTrue(screen.text.endswith("qa."))
        self.assertFalse(self.prefs.exists())


class MouseTests(FolderTreeTests):
    def test_a_click_on_a_folder_opens_it(self) -> None:
        screen = self.browser(self.project())
        click(screen, 3, fb.HEADER_ROWS + 1)  # the row of alpha
        self.assertEqual(screen.path, self.project("alpha"))

    def test_the_add_button_saves_and_the_up_and_hidden_buttons_work(self) -> None:
        screen = self.browser(self.project("alpha"))
        buttons = {action: start for action, _label, start, _end in screen.buttons()}
        self.assertIsNone(click(screen, buttons["hidden"], 1))
        self.assertTrue(screen.show_hidden)
        self.assertIsNone(click(screen, buttons["up"], 1))
        self.assertEqual(screen.path, self.project())
        self.assertEqual(click(screen, buttons["add"], 1), fb.RESULT_ADDED)
        self.assertEqual(read_workspace_prefs(self.prefs).added, (self.project(),))

    def test_a_click_on_the_path_row_starts_typing(self) -> None:
        screen = self.browser(self.project())
        click(screen, 2, 2)
        self.assertTrue(screen.typing)

    def test_the_wheel_moves_the_view_and_not_the_cursor(self) -> None:
        for index in range(40):
            os.makedirs(self.project("many", f"f{index:02d}"))
        screen = self.browser(self.project("many"))
        last = len(screen.entries()) - screen.list_height()

        def redraw_then_wheel(button: int) -> None:  # the event loop resizes (redraws) before every key or wheel report
            screen.resize(60, 20)
            wheel(screen, button)

        redraw_then_wheel(WHEEL_DOWN)
        self.assertEqual((screen.offset, screen.cursor), (fb.WHEEL_ROWS, 0))
        for _ in range(50):
            redraw_then_wheel(WHEEL_DOWN)
        self.assertEqual(screen.offset, last)
        redraw_then_wheel(WHEEL_UP)
        self.assertEqual(screen.offset, last - fb.WHEEL_ROWS)
        self.assertEqual(screen.cursor, 0)

    def test_a_click_on_the_scrollbar_column_does_nothing(self) -> None:
        screen = self.browser(self.project())
        click(screen, screen.cols - 1, fb.HEADER_ROWS + 2)
        self.assertEqual(screen.path, self.project())


class RenderTests(FolderTreeTests):
    def test_no_frame_line_is_wider_than_the_popup_for_long_cjk_names(self) -> None:
        screen = self.browser(self.project(CJK_NAME))
        for cols in (1, 8, 12, 25, 40, 60, 90):
            for rows in (1, 3, 5, 8, 20):
                frame = fb.render_folder_browser(screen, cols, rows)
                lines = frame.split("\n")
                self.assertLessEqual(len(lines), rows)
                for line in lines:
                    self.assertLessEqual(ui.display_width(ui.strip_ansi(line)), cols, (cols, rows))

    def test_the_scrollbar_is_drawn_only_when_the_list_overflows(self) -> None:
        screen = self.browser(self.project())
        bars = [segs[-1][0] for segs in fb.screen_rows(screen, screen.cols)[fb.HEADER_ROWS:fb.HEADER_ROWS + 3]]
        self.assertEqual(set(bars), {" "})
        for index in range(40):
            os.makedirs(self.project("many", f"f{index:02d}"))
        long_screen = self.browser(self.project("many"))
        bars = [segs[-1][0] for segs in fb.screen_rows(long_screen, long_screen.cols)[fb.HEADER_ROWS:-fb.FOOTER_ROWS]]
        self.assertIn(ui.SCROLL_THUMB, bars)
        self.assertIn(ui.SCROLL_TRACK, bars)

    def test_the_highlight_stops_before_the_scrollbar_column(self) -> None:
        screen = self.browser(self.project())
        row = fb.screen_rows(screen, screen.cols)[fb.HEADER_ROWS + screen.cursor]
        self.assertEqual(row[0][1], ui.REVERSE)
        self.assertNotEqual(row[-1][1], ui.REVERSE)

    def test_an_empty_folder_says_so(self) -> None:
        screen = self.browser(self.project("gamma", "deep"))
        texts = [ui.strip_ansi(fb.render_folder_browser(screen, 60, 20))]
        self.assertIn("(no subfolders)", texts[0])


class LaunchTests(FolderTreeTests):
    def setUp(self) -> None:
        super().setUp()
        config = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.root, "XDG_CACHE_HOME": self.root})
        config.start()
        self.addCleanup(config.stop)

    def run_main(self, argv: list[str], *, tty: bool = True) -> mock.Mock:
        browse = mock.Mock(return_value=0)
        with mock.patch.object(cli, "installed_provider_names", lambda: ["agy", "claude"]), \
                mock.patch.object(cli, "desk_cli_profile", functools.partial(desk_mod.desk_cli_profile, which=which_all)), \
                mock.patch.object(cli, "run_folder_browser", browse), \
                mock.patch.object(cli, "_stdin_is_tty", return_value=tty):
            self.exit_code = cli.main(argv, desk="desk-cli")
        return browse

    def test_the_flag_is_hidden_and_takes_an_optional_start(self) -> None:
        parser = cli.build_parser("desk-cli", desk_cli=True)
        self.assertNotIn("--folder-browser", parser.format_help())
        self.assertEqual(parser.parse_args(["--folder-browser"]).folder_browser, "")
        self.assertEqual(parser.parse_args(["--folder-browser", "/x"]).folder_browser, "/x")
        self.assertIsNone(parser.parse_args([]).folder_browser)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parser.parse_args(["--folder-browser", "--settings"])  # one mode at a time

    def test_main_runs_the_browser_on_the_given_workspaces_file(self) -> None:
        browse = self.run_main(["--folder-browser", self.project(), "--workspaces-file", str(self.prefs)])
        browse.assert_called_once_with(self.project(), self.prefs)
        self.assertEqual(self.exit_code, 0)

    def test_without_a_start_or_a_file_the_desks_own_workspaces_file_is_used(self) -> None:
        browse = self.run_main(["--folder-browser"])
        start, path = browse.call_args.args
        self.assertIsNone(start)
        self.assertEqual(path.name, "workspaces.json")

    def test_it_refuses_without_a_terminal(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            browse = self.run_main(["--folder-browser"], tty=False)
        browse.assert_not_called()
        self.assertEqual(self.exit_code, 1)

    def test_the_opener_runs_the_popup_with_the_start_and_the_file(self) -> None:
        calls: list[list[str]] = []

        def runner(argv: list[str]) -> subprocess.CompletedProcess:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        tmux = tl.Tmux(runner=runner, socket="desk-test")
        tl.open_folder_browser(tmux, get_provider("claude"), None, start="/home/u/p", workspaces_path=Path("/w/workspaces.json"))
        argv = calls[0]
        self.assertEqual(argv[:3], ["tmux", "-L", "desk-test"])
        self.assertEqual(argv[3], "display-popup")
        self.assertEqual(argv[argv.index("-w") + 1], str(fb.FOLDER_POPUP_SIZE[0]))
        self.assertEqual(argv[argv.index("-h") + 1], str(fb.FOLDER_POPUP_SIZE[1]))
        tokens = shlex.split(argv[-1])
        self.assertEqual(tokens[tokens.index("--folder-browser") + 1], "/home/u/p")
        self.assertEqual(tokens[tokens.index("--workspaces-file") + 1], "/w/workspaces.json")

    def test_the_opener_without_a_start_passes_an_empty_one(self) -> None:
        calls: list[list[str]] = []
        def runner(argv: list[str]) -> subprocess.CompletedProcess:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        tmux = tl.Tmux(runner=runner, socket="desk-test")
        tl.open_folder_browser(tmux, get_provider("claude"))
        tokens = shlex.split(calls[0][-1])
        self.assertEqual(tokens[tokens.index("--folder-browser") + 1], "")
        self.assertNotIn("--workspaces-file", tokens)


@unittest.skipUnless(shutil.which("tmux") and os.name == "posix", "needs tmux on a POSIX system")
class FolderBrowserPopupTests(FolderTreeTests):
    """The browser in a real ``display-popup``, with keys written to the client's terminal."""

    def setUp(self) -> None:
        super().setUp()
        bindir = Path(self.root) / "bin"
        bindir.mkdir()
        for name in ("claude", "agy"):  # the desk lists installed CLIs only, so fake ones are enough
            script = bindir / name
            script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            script.chmod(0o755)
        tmux_dir = Path(self.root) / "tmux"
        tmux_dir.mkdir()
        self.config_root = Path(self.root) / "config"
        self.env = dict(os.environ, TMUX="", TMUX_TMPDIR=str(tmux_dir), XDG_CONFIG_HOME=str(self.config_root),
                        XDG_CACHE_HOME=str(Path(self.root) / "cache"),
                        PATH=f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
        self.env.pop("CLI_AGENT_DESK_CLI_IN_TMUX", None)
        self.socket = f"desk-folder-test-{os.getpid()}"
        self.run_tmux("new-session", "-d", "-s", "desk-cli", "-x", "100", "-y", "30", "sleep 600")
        self.addCleanup(self.run_tmux, "kill-server")
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        self.master = master
        self.addCleanup(os.close, master)
        client = subprocess.Popen(["tmux", "-L", self.socket, "attach-session", "-t", "desk-cli"], stdin=slave,
                                  stdout=slave, stderr=slave, env=self.env, start_new_session=True)
        os.close(slave)
        self.addCleanup(_reap, client)
        for _ in range(50):  # the popup needs an attached client to open on
            if self.run_tmux("list-clients").stdout.strip():
                break
            time.sleep(0.1)

    def run_tmux(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["tmux", "-L", self.socket, *args], env=self.env, capture_output=True, text=True)

    def popup(self, start: str) -> subprocess.Popen:
        command = shlex.join(["env", f"XDG_CONFIG_HOME={self.config_root}", f"XDG_CACHE_HOME={Path(self.root) / 'cache'}",
                              f"PATH={self.env['PATH']}", sys.executable, str(WRAPPER), "--folder-browser", start,
                              "--workspaces-file", str(self.prefs)])
        process = subprocess.Popen(["tmux", "-L", self.socket, "display-popup", "-E", "-w", "60", "-h", "20", "-T",
                                    " Add workspace ", command], env=self.env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        self.addCleanup(_reap, process)
        return process

    def test_the_popup_opens_and_adding_the_folder_on_screen_saves_it(self) -> None:
        popup = self.popup(self.project())
        time.sleep(3)  # the browser starts and switches the terminal to raw mode before it reads keys
        self.assertIsNone(popup.poll(), "the popup stays open while the browser runs")
        os.write(self.master, b"j")  # down to alpha
        time.sleep(0.5)
        os.write(self.master, b"\r")  # into alpha
        time.sleep(0.5)
        os.write(self.master, b"a")  # add it
        _out, err = popup.communicate(timeout=10)
        self.assertEqual(popup.returncode, 0, err)
        self.assertEqual(json.loads(self.prefs.read_text(encoding="utf-8"))["added"], [self.project("alpha")])

    def test_q_closes_the_popup_without_saving(self) -> None:
        popup = self.popup(self.project())
        time.sleep(3)
        os.write(self.master, b"q")
        _out, err = popup.communicate(timeout=10)
        self.assertEqual(popup.returncode, 0, err)
        self.assertFalse(self.prefs.exists())


def _reap(process: subprocess.Popen) -> None:
    """Stop ``process`` if it still runs, and collect it, so no test leaves a child behind."""
    if process.poll() is None:
        process.kill()
    process.wait()
    for pipe in (process.stdout, process.stderr):
        if pipe is not None:
            pipe.close()


if __name__ == "__main__":
    unittest.main()
