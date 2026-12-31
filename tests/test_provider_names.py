"""Provider registry and name parameterization: an injected provider never leaks agy names.

Every tmux call goes through a recording fake runner, so no real tmux server is started.
The pane command strings still carry the launcher's bin name (``desk-agy``), which is not
per-provider yet; the leak checks skip it. The in-tmux marker is the provider's own.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import gtk_host as gh  # noqa: E402
from cli_agent_desk import tmux_launcher as tl  # noqa: E402
from cli_agent_desk import ui as ui_mod  # noqa: E402
from cli_agent_desk.active_state import default_state_path  # noqa: E402
from cli_agent_desk.data import ALL_WORKSPACES, ConversationSummary  # noqa: E402
from cli_agent_desk.layout_store import default_layout_path  # noqa: E402
from cli_agent_desk.models import ContextStats, QuotaInfo  # noqa: E402
from cli_agent_desk.providers import DEFAULT_PROVIDER, Provider, get_provider, provider_names  # noqa: E402
from cli_agent_desk.providers.agy import AGY_LABELS, AGY_TMUX  # noqa: E402
from cli_agent_desk.providers.base import TmuxNames, UiLabels  # noqa: E402
from cli_agent_desk.providers.claude import CLAUDE_LABELS  # noqa: E402
from cli_agent_desk.ui import ViewState  # noqa: E402
from helpers import isolate_user_config  # noqa: E402

setUpModule = isolate_user_config  # bridge switches sweep parked panes against the shared pins file
from cli_agent_desk.workspace_store import default_workspaces_path  # noqa: E402

FAKE_TMUX = TmuxNames(
    socket="fake-sock",
    session="fake-desk",
    in_tmux_env="FAKE_IN_TMUX",
    new_title="new fake session",
    option_prefix="fake",
    bin_name="fake-tui",
)
FAKE_LABELS = UiLabels(
    provider="fake",
    quota_title="Quota (fake.json)",
    run_status="Fake status",
    cache_read="Fake cache",
)
FAKE_DIR = Path("/nonexistent/fake-home/fake-tui")  # only paths are computed, nothing is read or written
CONVS = [
    ConversationSummary("abcdef12-0000", "Fake title", "p", 3, None, "/w/one", "", "RUNNING", ""),
    ConversationSummary("ffffff12-0000", "Other", "p", 1, None, "/w/two", "", "IDLE", ""),
]


class FakeProvider:
    name = "fake"
    command = "fake-cli"
    bin_name = FAKE_TMUX.bin_name
    tmux = FAKE_TMUX
    labels = FAKE_LABELS
    state_dir = FAKE_DIR / "state"
    config_dir = FAKE_DIR / "config"
    quota_path = FAKE_DIR / "quota.json"
    needs_discovery = False
    reports_status_since = False
    window_title = "Fake TUI"
    wm_class = "fake-tui"
    icon_name = "fake-tui"

    def list_conversations(self, limit: int = 200) -> list[ConversationSummary]:
        return list(CONVS)

    def running_ids(self) -> set[str]:
        return {conv.conversation_id for conv in CONVS if conv.is_running}

    def live_states(self) -> dict:
        return {}  # reports no live processes

    def live_stamp(self):
        return None

    def load_transcript(self, conv_id: str, *, stats_only: bool = False, max_messages=30):
        return [], ContextStats(conversation_id=conv_id)

    def transcript_path(self, conv_id: str):
        return None

    def transcript_stamp(self, conv_id: str):
        return None

    def load_quota(self) -> QuotaInfo | None:
        return QuotaInfo(model="fake", five_hour_remaining_pct=50.0, weekly_remaining_pct=None, updated_at=None)

    def new_argv(self, session_id: str | None = None) -> list[str]:
        return ["fake-cli"]

    def resume_argv(self, conv_id: str) -> list[str]:
        return ["fake-cli", "--resume", conv_id]

    def child_env(self, base=None) -> dict[str, str]:
        return dict(os.environ if base is None else base)

    def clean_user_text(self, raw: str) -> str:
        return raw


# Option values the fake tmux reports back, keyed by the full option name the launcher asks for.
_OPTION_VALUES = {
    "win": "@1", "left": "%0", "center": "%1", "right": "%2",
    "left_w": "26", "right_w": "26", "win_w": "120", "conv": "", "last_used": "0",
}
_TMUX_VALUES = {FAKE_TMUX.opt(name): value for name, value in _OPTION_VALUES.items()}


class Recorder:
    """Stands in for both tmux runners: records each argv and answers with plausible output."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self._next_pane = 10

    def runner(self, argv: list[str]):
        self.calls.append(argv)
        args = argv[3:]
        out = ""
        if "-P" in args:
            self._next_pane += 1
            out = f"%{self._next_pane}"
        elif args[0] == "display-message" and "-p" in args:
            fmt = args[-1]
            if "#{pane_in_mode}" in fmt:
                out = "0"
            elif "#{window_width}" in fmt:
                out = "120"
            elif "#{window_id}" in fmt:
                out = "@1"
            else:
                out = "\t".join(_TMUX_VALUES.get(token, "") for token in re.findall(r"#\{([^}]+)\}", fmt))
        elif args[0] == "show-options":
            out = _TMUX_VALUES.get(args[-1], "")
        elif args[0] == "list-panes":
            if "-s" in args:
                out = "%1\t@1\t0\tabcdef12-0000\t100\n%2\t@1\t0\t\t0"
            elif "#{pane_left}" in args[-1]:
                out = "%0 0\n%1 27\n%2 95"
            else:
                out = "%0 26 1\n%1 68 0\n%2 26 0"
        return type("Proc", (), {"returncode": 0, "stdout": out, "stderr": ""})()


def _leaked(argv: list[str]) -> list[str]:
    """Arguments that carry an agy name where the injected provider should have supplied its own."""
    bad = []
    for arg in argv:
        if "desk-agy" in arg:  # pane command strings carry the bin name, see module docstring
            continue
        if "agy" in arg.lower():
            bad.append(arg)
    return bad


class RegistryTests(unittest.TestCase):
    def test_default_provider_is_agy_and_is_registered(self) -> None:
        self.assertEqual(DEFAULT_PROVIDER, "agy")
        self.assertIn(DEFAULT_PROVIDER, provider_names())
        self.assertEqual(get_provider().name, "agy")
        self.assertEqual(get_provider(DEFAULT_PROVIDER).name, "agy")

    def test_unknown_name_is_a_value_error_that_lists_the_known_names(self) -> None:
        with self.assertRaises(ValueError) as caught:
            get_provider("nope")
        self.assertIn("'nope'", str(caught.exception))
        self.assertIn("agy", str(caught.exception))

    def test_fake_provider_satisfies_the_protocol(self) -> None:
        self.assertIsInstance(FakeProvider(), Provider)


class TmuxNameTests(unittest.TestCase):
    def test_option_names_come_from_the_prefix(self) -> None:
        self.assertEqual(FAKE_TMUX.opt("conv"), "@fake_conv")
        self.assertEqual(FAKE_TMUX.opt("left_w"), "@fake_left_w")
        self.assertEqual(AGY_TMUX.opt("conv"), "@agy_conv")

    def test_tmux_wrapper_takes_socket_and_session_from_its_names(self) -> None:
        recorder = Recorder()
        tmux = tl.Tmux(runner=recorder.runner, names=FAKE_TMUX)
        self.assertEqual(tmux.socket, "fake-sock")
        self.assertTrue(tmux.has_session())
        self.assertEqual(recorder.calls[-1], ["tmux", "-L", "fake-sock", "has-session", "-t", "fake-desk"])


class AccentTests(unittest.TestCase):
    def test_each_provider_has_its_own_accent(self) -> None:
        self.assertNotEqual(CLAUDE_LABELS.accent_sgr, AGY_LABELS.accent_sgr)
        self.assertNotEqual(CLAUDE_LABELS.accent_tmux, AGY_LABELS.accent_tmux)

    def test_each_provider_has_its_own_mascot(self) -> None:
        self.assertNotEqual(CLAUDE_LABELS.brand_art, AGY_LABELS.brand_art)
        self.assertEqual((CLAUDE_LABELS.brand_name, AGY_LABELS.brand_name), ("claude", "agy"))
        for labels, blocks in ((CLAUDE_LABELS, 5), (AGY_LABELS, 7)):
            with self.subTest(provider=labels.provider):
                self.assertEqual(sum(cell != "" for row in labels.brand_art for cell in row), blocks)
        self.assertEqual(FAKE_LABELS.brand_art, ())  # a provider without art gets no mascot

    def test_pane_active_border_takes_the_provider_accent(self) -> None:
        for name in ("claude", "agy"):
            with self.subTest(provider=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                provider = get_provider(name)
                recorder = Recorder()
                tmux = tl.Tmux(runner=recorder.runner, names=FAKE_TMUX)
                with mock.patch.object(tl, "load_conversations", side_effect=lambda *a, **k: list(CONVS)):
                    tl.create_workspace(tmux, 120, 35, "abcdef12-0000", "/w/one", root / "active.json", 15,
                                        root / "layout.json", root / "workspaces.json", provider=provider)
                self.assertIn(
                    ["tmux", "-L", FAKE_TMUX.socket, "set-option", "-w", "-t", FAKE_TMUX.session,
                     "pane-active-border-style", f"fg={provider.labels.accent_tmux}"],
                    recorder.calls,
                )


class LeakTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.recorder = Recorder()
        self.tmux = tl.Tmux(runner=self.recorder.runner, names=FAKE_TMUX)
        self.state = self.tmp / "active.json"
        self.layout = self.tmp / "layout.json"
        self.prefs = self.tmp / "workspaces.json"
        patch = mock.patch.object(tl, "load_conversations", side_effect=lambda *a, **k: list(CONVS))
        patch.start()
        self.addCleanup(patch.stop)

    def _all_argv(self) -> list[list[str]]:
        return [call for call in self.recorder.calls if call and call[0] == "tmux"]

    def test_a_full_workspace_lifecycle_uses_only_the_injected_names(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, "abcdef12-0000", "/w/one", self.state, 15, self.layout, self.prefs,
                            provider=FakeProvider())
        tl.ensure_workspace(self.tmux, 120, 35, 15, self.state, self.layout, self.prefs, provider=FakeProvider())
        tl.sync_collapsed_status(self.tmux)
        tl.toggle_pane(self.tmux, "left")
        tl.reset_pane_widths(self.tmux, total_cols=120, layout_path=self.layout)
        tl.save_current_tmux_widths(self.tmux, self.layout)

        calls = self._all_argv()
        self.assertTrue(calls)
        for argv in calls:
            self.assertEqual(argv[2], "fake-sock", argv)
            self.assertEqual(_leaked(argv), [], argv)
        joined = [arg for argv in calls for arg in argv]
        self.assertIn("fake-desk", joined)
        self.assertIn("@fake_win", joined)
        self.assertIn("@fake_center", joined)
        self.assertNotIn("agy-desk", joined)

    def test_the_bridge_switch_uses_the_injected_names(self) -> None:
        tl.create_workspace(self.tmux, 120, 35, "abcdef12-0000", "/w/one", self.state, 15, self.layout, self.prefs,
                            provider=FakeProvider())
        self.recorder.calls.clear()
        bridge = tl.TmuxBridge(self.tmux, self.state, "%1", provider=FakeProvider())
        bridge.switch(CONVS[1], ALL_WORKSPACES, [conv.conversation_id for conv in CONVS])

        calls = self._all_argv()
        for argv in calls:
            self.assertEqual(_leaked(argv), [], argv)
        joined = [arg for argv in calls for arg in argv]
        self.assertIn("@fake_last_used", joined)

    def test_state_config_and_layout_paths_follow_the_provider(self) -> None:
        fake = FakeProvider()
        self.assertEqual(default_state_path(fake), FAKE_DIR / "state" / "active.json")
        self.assertEqual(default_layout_path(fake), FAKE_DIR / "state" / "layout.json")
        self.assertEqual(default_workspaces_path(fake), FAKE_DIR / "config" / "workspaces.json")
        for path in (default_state_path(fake), default_layout_path(fake), default_workspaces_path(fake)):
            self.assertNotIn("agy", str(path))

    def test_the_right_pane_uses_the_injected_labels(self) -> None:
        state = ViewState(labels=FAKE_LABELS, quota=FakeProvider().load_quota(), pinned=CONVS[0])
        state.transcript = ([], ContextStats(conversation_id="abcdef12-0000"))
        frame = ui_mod.render_pane("right", state, 60, 30)
        self.assertIn("Quota (fake.json)", frame)
        self.assertIn("Fake status", frame)
        self.assertNotIn("agy", frame.lower())

    def test_app_launches_the_injected_cli_and_names_its_state_file(self) -> None:
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        app = app_mod.App(interval=15.0, fd=slave, provider=FakeProvider(), tmux=self.tmux)
        self.assertEqual(app.state_path, FAKE_DIR / "state" / "active.json")
        self.assertEqual(app.state.labels, FAKE_LABELS)
        self.assertIs(app._tmux_client(), self.tmux)

        with mock.patch.object(app_mod.subprocess, "run") as run, \
                mock.patch.object(app_mod.App, "_leave_screen"), mock.patch.object(app_mod.App, "_enter_screen"):
            app.state.conversations = list(CONVS)
            app.state.workspaces = [ALL_WORKSPACES, "/w/one"]
            app._activate(None)
            app._activate(CONVS[0])
        self.assertEqual(run.call_args_list[0][0][0], ["fake-cli"])
        self.assertEqual(run.call_args_list[1][0][0], ["fake-cli", "--resume", "abcdef12-0000"])

    def test_gtk_child_env_drops_the_injected_in_tmux_marker(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_IN_TMUX": "1", "TMUX": "x"}, clear=True):
            env = gh._child_env("#000000", FakeProvider())
        self.assertFalse(any(item.startswith("FAKE_IN_TMUX=") for item in env))
        self.assertFalse(any(item.startswith("TMUX=") for item in env))


if __name__ == "__main__":
    unittest.main()
