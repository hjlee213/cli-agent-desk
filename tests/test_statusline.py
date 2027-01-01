"""statusLine hook (``bin/statusline-usage``) and ``--install-statusline``: caches are written in the shape the providers read."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import statusline  # noqa: E402
from cli_agent_desk.__main__ import main  # noqa: E402
from cli_agent_desk.providers.agy import load_quota as load_agy_quota  # noqa: E402
from cli_agent_desk.providers.claude import load_quota as load_claude_quota  # noqa: E402

NOW = 1_800_000_000
CLAUDE_PAYLOAD = {
    "model": {"id": "claude-sonnet-5-5", "display_name": "Sonnet 5.5"},
    "rate_limits": {
        "five_hour": {"used_percentage": 8, "resets_at": NOW + 3600},
        "seven_day": {"used_percentage": 26, "resets_at": NOW + 86400},
    },
}
AGY_PAYLOAD = {
    "model": {"display_name": "Gemini 4 Hydrogen (High)"},
    "email": "someone@example.com",
    "quota": {
        "gemini-5h": {"remaining_fraction": 0.25, "reset_time": "2026-12-01T08:42:40Z", "reset_in_seconds": 15778},
        "gemini-weekly": {"remaining_fraction": 0.5, "reset_time": "2026-12-03T07:02:07Z"},
        "broken": {"remaining_fraction": "n/a"},
    },
}


def run_hook(name: str, payload: object, quota_path: Path) -> str:
    """Feed ``payload`` to the hook with the provider's cache redirected to ``quota_path``; returns what it prints."""
    stdin = io.StringIO(payload if isinstance(payload, str) else json.dumps(payload))
    stdout = io.StringIO()
    with mock.patch.object(statusline, "get_provider", return_value=SimpleNamespace(quota_path=quota_path)):
        statusline.run_hook(name, stdin, stdout, now=NOW)
    return stdout.getvalue()


class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.quota = Path(tmp.name) / "ai-usage" / "q.json"

    def test_claude_cache_is_read_back_by_the_provider(self) -> None:
        self.assertEqual(run_hook("claude", CLAUDE_PAYLOAD, self.quota), "Sonnet 5.5\n")
        quota = load_claude_quota(self.quota, now=NOW)
        self.assertEqual((quota.five_hour_remaining_pct, quota.weekly_remaining_pct), (92.0, 74.0))
        self.assertEqual(quota.model, "Sonnet 5.5")
        self.assertEqual(quota.updated_at, datetime.fromtimestamp(NOW, tz=timezone.utc))

    def test_agy_cache_is_read_back_and_drops_unread_fields(self) -> None:
        self.assertEqual(run_hook("agy", AGY_PAYLOAD, self.quota), "Gemini 4 Hydrogen (High)\n")
        quota = load_agy_quota(self.quota)
        self.assertEqual((quota.five_hour_remaining_pct, quota.weekly_remaining_pct), (25.0, 50.0))
        written = json.loads(self.quota.read_text(encoding="utf-8"))
        self.assertNotIn("email", written)
        self.assertEqual(set(written["quota"]), {"gemini-5h", "gemini-weekly"})
        self.assertNotIn("reset_in_seconds", written["quota"]["gemini-5h"])

    def test_a_window_the_payload_lacks_keeps_its_last_figures(self) -> None:
        run_hook("claude", CLAUDE_PAYLOAD, self.quota)
        run_hook("claude", {"rate_limits": {"five_hour": {"used_percentage": 10, "resets_at": NOW + 3600}}}, self.quota)
        written = json.loads(self.quota.read_text(encoding="utf-8"))
        self.assertEqual(written["five_hour"], {"used_pct": 10, "resets_at": NOW + 3600})
        self.assertEqual(written["seven_day"], {"used_pct": 26, "resets_at": NOW + 86400})  # kept, not erased
        quota = load_claude_quota(self.quota, now=NOW)
        self.assertEqual((quota.five_hour_remaining_pct, quota.weekly_remaining_pct), (90.0, 74.0))

    def test_an_agy_quota_the_payload_lacks_keeps_its_last_figures(self) -> None:
        run_hook("agy", AGY_PAYLOAD, self.quota)
        run_hook("agy", {"quota": {"gemini-5h": {"remaining_fraction": 0.75}}}, self.quota)
        written = json.loads(self.quota.read_text(encoding="utf-8"))
        self.assertEqual(written["quota"]["gemini-5h"], {"remaining_fraction": 0.75})
        self.assertEqual(written["quota"]["gemini-weekly"]["remaining_fraction"], 0.5)  # kept, not erased
        quota = load_agy_quota(self.quota)
        self.assertEqual((quota.five_hour_remaining_pct, quota.weekly_remaining_pct), (75.0, 50.0))

    def test_payload_without_figures_keeps_the_last_cache(self) -> None:
        run_hook("claude", CLAUDE_PAYLOAD, self.quota)
        before = self.quota.read_text(encoding="utf-8")
        out = run_hook("claude", {"model": {"display_name": "Sonnet 5.5"}}, self.quota)
        self.assertEqual(out, "Sonnet 5.5\n")  # the status line is still printed
        self.assertEqual(self.quota.read_text(encoding="utf-8"), before)

    def test_missing_figures_do_not_create_the_cache(self) -> None:
        self.assertEqual(run_hook("agy", {"quota": {}}, self.quota), "agy\n")
        self.assertFalse(self.quota.exists())

    def test_a_window_with_only_a_reset_time_is_kept_without_a_used_value(self) -> None:
        payload = {"rate_limits": {"five_hour": {"resets_at": NOW + 5}, "seven_day": {"used_percentage": True}}}
        run_hook("claude", payload, self.quota)
        written = json.loads(self.quota.read_text(encoding="utf-8"))
        self.assertEqual(written["five_hour"], {"resets_at": NOW + 5})
        self.assertNotIn("seven_day", written)

    def test_bad_stdin_prints_the_provider_name_and_writes_nothing(self) -> None:
        for text in ("", "not json", "[1, 2]", "null"):
            with self.subTest(stdin=text):
                self.assertEqual(run_hook("claude", text, self.quota), "claude\n")
                self.assertFalse(self.quota.exists())

    def test_unwritable_cache_directory_does_not_raise(self) -> None:
        with mock.patch.object(statusline, "atomic_write_json", side_effect=PermissionError("read-only")):
            self.assertEqual(run_hook("claude", CLAUDE_PAYLOAD, self.quota), "Sonnet 5.5\n")

    def test_bin_script_writes_under_xdg_cache_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "XDG_CACHE_HOME": tmp}
            result = subprocess.run(
                [sys.executable, str(statusline.HOOK_PATH), "claude"],
                input=json.dumps(CLAUDE_PAYLOAD), capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual((result.returncode, result.stdout), (0, "Sonnet 5.5\n"), result.stderr)
            self.assertTrue((Path(tmp) / "ai-usage" / "claude.json").is_file())

    def test_main_rejects_an_unknown_provider(self) -> None:
        with mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(statusline.main(["gemini"]), 2)
            self.assertEqual(statusline.main([]), 2)


class QuotaHookToggleTests(unittest.TestCase):
    """The settings screen's quota rows: ``toggle_hook`` adds or removes our statusLine and changes nothing else."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root / "claude")})
        env.start()
        self.addCleanup(env.stop)
        agy = mock.patch.object(statusline, "AGY_DATA_DIR", self.root / "agy")
        agy.start()
        self.addCleanup(agy.stop)
        self.settings = self.root / "claude" / "settings.json"
        self.backup = self.root / "claude" / "settings.json.bak"
        self.hook = {"type": "command", "command": statusline.hook_command("claude")}

    def write(self, text: str) -> None:
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(text, encoding="utf-8")

    def read(self) -> str:
        return self.settings.read_text(encoding="utf-8")

    def test_a_missing_file_is_off_and_turning_it_on_creates_it_with_only_the_hook(self) -> None:
        self.assertEqual(statusline.hook_state("claude"), "off")
        self.assertEqual(statusline.toggle_hook("claude"), "on; restart claude to apply")
        self.assertEqual(json.loads(self.read()), {"statusLine": self.hook})
        self.assertEqual(statusline.hook_state("claude"), "on")
        self.assertFalse(self.backup.exists())  # there was no file to back up

    def test_turning_on_and_off_keeps_the_other_keys_and_backs_up_the_file_first(self) -> None:
        original = '{"theme": "dark", "hooks": {"Stop": []}}'
        self.write(original)
        self.assertEqual(statusline.toggle_hook("claude"), "on; restart claude to apply")
        self.assertEqual(json.loads(self.read()), {"theme": "dark", "hooks": {"Stop": []}, "statusLine": self.hook})
        self.assertEqual(self.backup.read_text(encoding="utf-8"), original)
        self.assertEqual(statusline.toggle_hook("claude"), "off; restart claude to apply")
        self.assertEqual(json.loads(self.read()), {"theme": "dark", "hooks": {"Stop": []}})

    def test_a_null_statusline_is_off(self) -> None:
        self.write('{"statusLine": null}')
        self.assertEqual(statusline.hook_state("claude"), "off")
        statusline.toggle_hook("claude")
        self.assertEqual(json.loads(self.read()), {"statusLine": self.hook})

    def test_any_other_statusline_is_custom_and_is_never_written(self) -> None:
        cases = {
            "another command": {"type": "command", "command": "my-bar"},
            "hook inside a wrapper": {"type": "command", "command": f"my-bar | {statusline.hook_command('claude')}"},
            "hook of another checkout": {"type": "command", "command": "python3 /elsewhere/bin/statusline-usage claude"},
            "hook with an extra key": {**self.hook, "padding": 0},
        }
        for label, entry in cases.items():
            with self.subTest(label):
                text = json.dumps({"statusLine": entry})
                self.write(text)
                self.assertEqual(statusline.hook_state("claude"), "custom")
                self.assertIn("left as it is", statusline.toggle_hook("claude"))
                self.assertEqual(self.read(), text)
        self.write(json.dumps({"statusLine": {"type": "command", "command": "python3 /elsewhere/bin/statusline-usage claude"}}))
        self.assertIn("not as this checkout's entry", statusline.toggle_hook("claude"))
        self.assertFalse(self.backup.exists())

    def test_a_file_that_is_not_a_json_object_is_unreadable_and_never_written(self) -> None:
        for text in ("{broken", "[1, 2]", ""):
            with self.subTest(text=text):
                self.write(text)
                self.assertEqual(statusline.hook_state("claude"), "unreadable")
                self.assertIn("left as it is", statusline.toggle_hook("claude"))
                self.assertEqual(self.read(), text)
        self.assertFalse(self.backup.exists())

    def test_a_symlinked_settings_file_is_written_through_and_the_link_stays(self) -> None:
        dotfiles = self.root / "dotfiles"
        dotfiles.mkdir()
        target = dotfiles / "settings.json"
        target.write_text('{"theme": "dark"}', encoding="utf-8")
        self.settings.parent.mkdir(parents=True)
        self.settings.symlink_to(target)
        self.assertEqual(statusline.toggle_hook("claude"), "on; restart claude to apply")
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"theme": "dark", "statusLine": self.hook})
        self.assertEqual((dotfiles / "settings.json.bak").read_text(encoding="utf-8"), '{"theme": "dark"}')
        self.assertFalse(self.backup.exists())  # the backup sits beside the file that changed

    def test_a_broken_symlink_is_unreadable_and_its_target_is_not_created(self) -> None:
        self.settings.parent.mkdir(parents=True)
        self.settings.symlink_to(self.root / "missing.json")
        self.assertEqual(statusline.hook_state("claude"), "unreadable")
        self.assertIn("broken symlink", statusline.toggle_hook("claude"))
        self.assertFalse((self.root / "missing.json").exists())

    def test_the_file_keeps_its_permissions(self) -> None:
        self.write("{}")
        self.settings.chmod(0o600)
        statusline.toggle_hook("claude")
        self.assertEqual(os.stat(self.settings).st_mode & 0o777, 0o600)

    def test_a_failed_backup_or_save_changes_nothing(self) -> None:
        original = '{"theme": "dark"}'
        self.write(original)
        with mock.patch.object(statusline, "atomic_write_json", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(statusline.toggle_hook("claude"), f"could not save {self.settings}: Permission denied")
        with mock.patch.object(statusline.shutil, "copy2", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(statusline.toggle_hook("claude"),
                             f"could not save {self.settings}: No space left on device")
        self.assertEqual(self.read(), original)
        self.assertEqual(self.backup.read_text(encoding="utf-8"), original)  # the backup is taken before any write

    def test_agy_has_its_own_settings_file(self) -> None:
        self.assertEqual(statusline.toggle_hook("agy"), "on; restart agy to apply")
        written = json.loads((self.root / "agy" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(written, {"statusLine": {"type": "command", "command": statusline.hook_command("agy")}})
        self.assertFalse(self.settings.exists())


class InstallInstructionsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.dir)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.settings = self.dir / "settings.json"

    def test_no_settings_file_prints_the_entry_to_add(self) -> None:
        text = statusline.install_instructions("claude")
        self.assertIn(str(self.settings), text)
        self.assertIn(f'"command": "python3 {statusline.HOOK_PATH} claude"', text)
        self.assertFalse(self.settings.exists())  # printing never creates or edits the file

    def test_settings_without_a_statusline_prints_the_entry_to_add(self) -> None:
        self.settings.write_text('{"theme": "dark"}', encoding="utf-8")
        self.assertIn('"statusLine"', statusline.install_instructions("claude"))

    def test_existing_statusline_is_left_alone_and_shown(self) -> None:
        original = '{"statusLine": {"type": "command", "command": "my-bar"}}'
        self.settings.write_text(original, encoding="utf-8")
        text = statusline.install_instructions("claude")
        self.assertIn("left untouched", text)
        self.assertIn("my-bar", text)
        self.assertIn(statusline.hook_command("claude"), text)
        self.assertEqual(self.settings.read_text(encoding="utf-8"), original)

    def test_already_installed_says_nothing_to_add(self) -> None:
        entry = {"statusLine": {"type": "command", "command": statusline.hook_command("claude")}}
        self.settings.write_text(json.dumps(entry), encoding="utf-8")
        self.assertIn("nothing to add", statusline.install_instructions("claude"))

    def test_unreadable_settings_are_reported_not_overwritten(self) -> None:
        self.settings.write_text("{oops", encoding="utf-8")
        self.assertIn("could not be read", statusline.install_instructions("claude"))
        self.assertEqual(self.settings.read_text(encoding="utf-8"), "{oops")

    def test_agy_uses_its_own_settings_file(self) -> None:
        with mock.patch.object(statusline, "AGY_DATA_DIR", self.dir / "agy"):
            self.assertIn(str(self.dir / "agy" / "settings.json"), statusline.install_instructions("agy"))
            self.assertIn("statusline-usage", statusline.hook_command("agy"))

    def test_cli_flag_prints_for_the_chosen_provider(self) -> None:
        for provider in ("claude", "agy"):
            with self.subTest(provider=provider), mock.patch("sys.stdout", new=io.StringIO()) as out:
                self.assertEqual(main(["--provider", provider, "--install-statusline"]), 0)
                self.assertIn(f"statusline-usage {provider}", out.getvalue())


if __name__ == "__main__":
    unittest.main()
