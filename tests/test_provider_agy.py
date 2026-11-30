"""AgyProvider satisfies the Provider protocol, and its names and labels match today's agy literals."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_tui.providers.agy import AGY_LABELS, AGY_TMUX, AgyProvider  # noqa: E402
from agy_tui.providers.base import Provider  # noqa: E402


class AgyProviderTests(unittest.TestCase):
    def test_satisfies_the_provider_protocol(self) -> None:
        self.assertIsInstance(AgyProvider(), Provider)

    def test_tmux_names_match_the_agy_literals(self) -> None:
        self.assertEqual(
            (AGY_TMUX.socket, AGY_TMUX.session, AGY_TMUX.in_tmux_env, AGY_TMUX.new_title,
             AGY_TMUX.composer_buffer, AGY_TMUX.option_prefix),
            ("agy-tui", "agy-desktop", "AGY_TUI_IN_TMUX", "new agy session", "agy-composer", "agy"),
        )

    def test_ui_labels_match_the_agy_literals(self) -> None:
        self.assertEqual(
            (AGY_LABELS.provider, AGY_LABELS.quota_title, AGY_LABELS.run_status, AGY_LABELS.cache_read,
             AGY_LABELS.switch_hint, AGY_LABELS.new_session_title),
            ("agy", "Quota (agy.json)", "Run status", "Cache read", "^G→agy", "New agy session"),
        )
        self.assertEqual(
            AGY_LABELS.new_session_hint,
            "Press Enter to start new agy session here, or o to open in new window.",
        )

    def test_bin_name_is_the_agy_launcher(self) -> None:
        self.assertEqual(AgyProvider().bin_name, "agy-tui")
        self.assertEqual(AGY_TMUX.bin_name, "agy-tui")

    def test_argv_delegates_to_the_agy_commands(self) -> None:
        provider = AgyProvider()
        self.assertEqual(provider.new_argv(None), ["agy"])
        self.assertEqual(provider.resume_argv("abc"), ["agy", "-r", "abc"])


if __name__ == "__main__":
    unittest.main()
