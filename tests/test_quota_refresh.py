"""On-demand quota refresh: the CLIs' replies, the throttle, the cache write, the background job and the App's refresh key.

No test runs the real claude or agy. Every call goes through an injected ``run``, and every cache, stamp and state file
lives in a temp directory, so the user's real ~/.cache/ai-usage is never written.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import app as app_mod  # noqa: E402
from cli_agent_desk import quota_refresh as qr  # noqa: E402
from cli_agent_desk.app import App  # noqa: E402
from cli_agent_desk.providers.agy import AgyProvider  # noqa: E402
from cli_agent_desk.providers.claude import ClaudeProvider  # noqa: E402
from cli_agent_desk.ui import ViewState  # noqa: E402

NOW = datetime(2027, 1, 1, 4, 0, tzinfo=timezone.utc)
NOW_TS = NOW.timestamp()

CLAUDE_TEXT = (
    "You are currently using your subscription to power your Claude Code usage\n\n"
    "Current session: 46% used · 4h 39m of 5h · resets Jan 1, 4:50am (UTC)\n"
    "Current week (all models): 52% used · day 6 of 7 · resets Jan 2, 10pm (UTC)\n\n"
    "What's contributing to your usage?\n"
)
CLAUDE_REPLY = json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 0,
                           "result": CLAUDE_TEXT})
AGY_REPLY = json.dumps({
    "status": "SUCCESS", "conversation_id": "", "num_turns": 0,
    "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.82, "reset_time": "2027-01-03T01:40:09Z"},
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.88, "reset_time": "2027-01-01T05:45:11Z"},
        ]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1},
            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1},
        ]},
    ]}},
})


class FakeRun:
    """Stands in for subprocess.run: records each call and answers with a canned reply or raises."""

    def __init__(self, stdout: str = "", returncode: int = 0, error: BaseException | None = None,
                 before=None) -> None:
        self.stdout, self.returncode, self.error, self.before = stdout, returncode, error, before
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if self.before is not None:
            self.before()
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess(argv, self.returncode, stdout=self.stdout, stderr="")


def route(claude_stdout: str = CLAUDE_REPLY, agy_stdout: str = AGY_REPLY):
    """A runner that answers each provider by its argv: claude runs ``-p``, agy runs ``usage``."""
    def run(argv, **kwargs):
        text = claude_stdout if "-p" in argv else agy_stdout
        return subprocess.CompletedProcess(argv, 0, stdout=text, stderr="")
    return run


def fake_provider(name: str, root: Path, command: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(name=name, command=command or name, quota_path=root / f"{name}.json",
                           state_dir=root / "state", child_env=lambda base=None: {})


class ParseTests(unittest.TestCase):
    def test_claude_reply_gives_both_windows_with_their_reset_times(self) -> None:
        figures = qr.parse_claude(CLAUDE_REPLY, NOW_TS)
        self.assertEqual(figures, {
            "five_hour": {"used_pct": 46, "resets_at": int(datetime(2027, 1, 1, 4, 50, tzinfo=timezone.utc).timestamp())},
            "seven_day": {"used_pct": 52, "resets_at": int(datetime(2027, 1, 2, 22, 0, tzinfo=timezone.utc).timestamp())},
        })

    def test_a_last_known_snapshot_is_not_the_current_figure(self) -> None:
        text = CLAUDE_TEXT + "\nShowing last-known usage (fetched 10m ago)\n"
        self.assertIsNone(qr.parse_claude(json.dumps({"subtype": "success", "result": text}), NOW_TS))

    def test_error_replies_and_rate_limit_messages_fail(self) -> None:
        self.assertIsNone(qr.parse_claude(json.dumps({"subtype": "success", "is_error": True, "result": CLAUDE_TEXT}), NOW_TS))
        self.assertIsNone(qr.parse_claude(json.dumps({"subtype": "error_max_turns", "result": CLAUDE_TEXT}), NOW_TS))
        limited = json.dumps({"subtype": "success", "result": "The usage endpoint is rate limited until 3:14am"})
        self.assertIsNone(qr.parse_claude(limited, NOW_TS))
        self.assertIsNone(qr.parse_claude("not json", NOW_TS))

    def test_the_reset_year_is_the_one_nearest_to_now(self) -> None:
        before_new_year = datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc).timestamp()
        figures = qr.parse_claude(json.dumps({"subtype": "success", "result": "Current session: 3% used · resets Jan 1, 1am (UTC)"}),
                                  before_new_year)
        self.assertEqual(figures["five_hour"]["resets_at"], int(datetime(2027, 1, 1, 1, 0, tzinfo=timezone.utc).timestamp()))
        after_new_year = datetime(2027, 1, 1, 0, 30, tzinfo=timezone.utc).timestamp()
        figures = qr.parse_claude(json.dumps({"subtype": "success", "result": "Current session: 3% used · resets Dec 31, 11pm (UTC)"}),
                                  after_new_year)
        self.assertEqual(figures["five_hour"]["resets_at"], int(datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc).timestamp()))

    def test_an_unknown_zone_keeps_the_percentage_and_drops_the_reset(self) -> None:
        text = "Current session: 12% used · resets Jan 1, 4:50am (Nowhere/Atlantis)"
        figures = qr.parse_claude(json.dumps({"subtype": "success", "result": text}), NOW_TS)
        self.assertEqual(figures, {"five_hour": {"used_pct": 12, "resets_at": None}})

    def test_agy_buckets_become_quota_entries(self) -> None:
        quota = qr.parse_agy(AGY_REPLY, NOW_TS)
        self.assertEqual(quota["gemini-5h"], {"remaining_fraction": 0.88, "reset_time": "2027-01-01T05:45:11Z"})
        self.assertEqual(quota["3p-5h"], {"remaining_fraction": 1.0})
        self.assertEqual(set(quota), {"gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly"})

    def test_agy_failure_or_no_buckets_fail(self) -> None:
        self.assertIsNone(qr.parse_agy(json.dumps({"status": "ERROR", "command": {"data": {"groups": []}}}), NOW_TS))
        self.assertIsNone(qr.parse_agy(json.dumps({"status": "SUCCESS", "command": {"data": {"groups": [{"buckets": []}]}}}), NOW_TS))
        self.assertIsNone(qr.parse_agy("", NOW_TS))

    def test_the_argv_makes_no_model_turn_and_saves_no_conversation(self) -> None:
        argv = qr.argv_for("claude", "claude")
        for part in ("-p", "/usage", "--output-format", "json", "--no-session-persistence"):
            self.assertIn(part, argv)
        self.assertEqual(qr.argv_for("agy", "agy"), ["agy", "usage", "--json"])


class ThrottleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.provider = fake_provider("claude", self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_the_first_call_is_allowed_and_claims_the_slot(self) -> None:
        due, waiting = qr.plan([self.provider], NOW_TS)
        self.assertEqual(due, [self.provider])
        self.assertEqual(waiting, [])
        self.assertTrue((self.root / "state" / qr.STAMP_NAME).is_file())

    def test_a_second_call_inside_the_interval_waits(self) -> None:
        qr.plan([self.provider], NOW_TS)
        due, waiting = qr.plan([self.provider], NOW_TS + 10)
        self.assertEqual(due, [])
        self.assertEqual([(item.name, item.status, round(item.wait)) for item in waiting], [("claude", qr.THROTTLED, 20)])

    def test_after_the_interval_the_call_is_allowed_again(self) -> None:
        qr.plan([self.provider], NOW_TS)
        due, _waiting = qr.plan([self.provider], NOW_TS + qr.MIN_INTERVAL + 1)
        self.assertEqual(due, [self.provider])

    def test_a_stamp_from_the_future_or_an_unreadable_one_does_not_hold_the_refresh(self) -> None:
        state = self.root / "state"
        state.mkdir(parents=True)
        (state / qr.STAMP_NAME).write_text(json.dumps({"at": NOW_TS + 500}), encoding="utf-8")
        self.assertEqual(qr.wait_seconds(self.provider, NOW_TS), 0.0)
        (state / qr.STAMP_NAME).write_text("garbage", encoding="utf-8")
        self.assertEqual(qr.wait_seconds(self.provider, NOW_TS), 0.0)

    def test_a_state_directory_that_cannot_be_written_still_allows_the_call(self) -> None:
        blocker = self.root / "state"
        blocker.write_text("a file, not a directory", encoding="utf-8")
        due, _waiting = qr.plan([self.provider], NOW_TS)
        self.assertEqual(due, [self.provider])


class RefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.claude = fake_provider("claude", self.root)
        self.agy = fake_provider("agy", self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def cache(self, provider) -> dict:
        return json.loads(provider.quota_path.read_text(encoding="utf-8"))

    def test_claude_refresh_writes_the_cache_in_the_hook_schema(self) -> None:
        self.claude.quota_path.write_text(json.dumps({"provider": "claude", "source": "statusline", "model": "Sonnet 5.6",
                                                      "updated_at": 1}), encoding="utf-8")
        run = FakeRun(CLAUDE_REPLY)
        outcome = qr.refresh(self.claude, run=run, now=lambda: NOW_TS)
        self.assertEqual(outcome.status, qr.OK)
        argv, kwargs = run.calls[0]
        self.assertEqual(argv[:3], ["claude", "-p", "/usage"])
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"], qr.CALL_TIMEOUT)
        record = self.cache(self.claude)
        self.assertEqual(record["provider"], "claude")
        self.assertEqual(record["source"], qr.SOURCE)
        self.assertEqual(record["updated_at"], int(NOW_TS))
        self.assertEqual(record["model"], "Sonnet 5.6")  # not returned by /usage, so kept
        self.assertEqual(record["five_hour"]["used_pct"], 46)
        self.assertEqual(record["seven_day"]["used_pct"], 52)
        self.assertEqual(record["raw_rate_limits"]["five_hour"]["used_percentage"], 46)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["claude.json"])  # no temp file left behind

    def test_agy_refresh_keeps_plan_tier_email_and_model_and_the_other_buckets(self) -> None:
        self.agy.quota_path.write_text(json.dumps({
            "provider": "agy", "source": "statusline", "updated_at": 1, "plan_tier": "Google AI Pro",
            "email": "someone@example.invalid", "model": "Gemini Neon (Medium)",
            "quota": {"gemini-5h": {"remaining_fraction": 0.1}, "extra-bucket": {"remaining_fraction": 0.5}},
        }), encoding="utf-8")
        outcome = qr.refresh(self.agy, run=FakeRun(AGY_REPLY), now=lambda: NOW_TS)
        self.assertEqual(outcome.status, qr.OK)
        record = self.cache(self.agy)
        self.assertEqual((record["plan_tier"], record["email"], record["model"]), ("Google AI Pro", "someone@example.invalid", "Gemini Neon (Medium)"))
        self.assertEqual(record["quota"]["gemini-5h"]["remaining_fraction"], 0.88)
        self.assertEqual(record["quota"]["extra-bucket"], {"remaining_fraction": 0.5})
        self.assertEqual(record["source"], qr.SOURCE)

    def test_a_failed_call_keeps_the_old_cache_byte_for_byte(self) -> None:
        for run in (FakeRun("", returncode=1), FakeRun(error=subprocess.TimeoutExpired("claude", 60)),
                    FakeRun(error=FileNotFoundError("claude")), FakeRun("garbage")):
            self.claude.quota_path.write_text('{"five_hour": {"used_pct": 71}}', encoding="utf-8")
            outcome = qr.refresh(self.claude, run=run, now=lambda: NOW_TS)
            self.assertEqual((outcome.name, outcome.status), ("claude", qr.FAILED))
            self.assertEqual(self.claude.quota_path.read_text(encoding="utf-8"), '{"five_hour": {"used_pct": 71}}')

    def test_a_newer_record_written_by_the_hook_during_the_call_is_not_overwritten(self) -> None:
        hook_record = {"provider": "claude", "source": "statusline", "updated_at": int(NOW_TS) + 5,
                       "five_hour": {"used_pct": 60, "resets_at": None}}

        def hook_writes() -> None:  # the CLI's statusLine hook draws while the query runs
            self.claude.quota_path.write_text(json.dumps(hook_record), encoding="utf-8")

        outcome = qr.refresh(self.claude, run=FakeRun(CLAUDE_REPLY, before=hook_writes), now=lambda: NOW_TS)
        self.assertEqual(outcome.status, qr.OK)  # the cache is fresh, so the notice is still "refreshed"
        self.assertEqual(self.cache(self.claude), hook_record)

    def test_an_older_record_is_replaced_by_the_refresh(self) -> None:
        self.claude.quota_path.write_text(json.dumps({"provider": "claude", "updated_at": int(NOW_TS) - 60}), encoding="utf-8")
        qr.refresh(self.claude, run=FakeRun(CLAUDE_REPLY), now=lambda: NOW_TS)
        self.assertEqual(self.cache(self.claude)["five_hour"]["used_pct"], 46)


class JobTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_each_provider_is_refreshed_and_the_job_reports_when_all_are_done(self) -> None:
        claude, agy = fake_provider("claude", self.root), fake_provider("agy", self.root)
        finished = []
        job = qr.Job([claude, agy], on_done=lambda: finished.append(True), run=route())
        job.start()
        deadline = time.monotonic() + 5
        while not job.done and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(job.done)
        self.assertEqual(finished, [True])
        self.assertEqual(sorted((item.name, item.status) for item in job.outcomes()), [("agy", qr.OK), ("claude", qr.OK)])
        self.assertTrue(claude.quota_path.is_file() and agy.quota_path.is_file())

    def test_an_empty_job_is_done_at_once(self) -> None:
        self.assertTrue(qr.Job([]).done)

    def test_a_crashing_provider_still_finishes_the_job_as_failed(self) -> None:
        claude = fake_provider("claude", self.root)

        def crash(argv, **kwargs):
            raise RuntimeError("a bug in the parser")

        job = qr.Job([claude], run=crash)
        job.start()
        deadline = time.monotonic() + 5
        while not job.done and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(job.done)
        self.assertEqual([(item.name, item.status) for item in job.outcomes()], [("claude", qr.FAILED)])

    def test_notices_name_the_failures_and_fit_one_short_line(self) -> None:
        self.assertEqual(qr.notice_for([qr.Outcome("claude", qr.OK), qr.Outcome("agy", qr.FAILED)]),
                         "quota refresh failed: agy")
        self.assertEqual(qr.notice_for([qr.Outcome("claude", qr.OK)]), "quota refreshed")
        self.assertEqual(qr.notice_for([qr.Outcome("agy", qr.THROTTLED, 12.2)]), "quota: try again in 13 s")
        self.assertLessEqual(len(qr.notice_for([qr.Outcome("claude", qr.FAILED), qr.Outcome("agy", qr.FAILED)])), 40)


class AppRefreshKeyTests(unittest.TestCase):
    """The refresh key in the right pane: re-read at once, the query in the background, the result shown for 3 s."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.provider = ClaudeProvider(claude_dir=self.root / "claude", state_dir=self.root / "state",
                                       quota_path=self.root / "claude.json")
        self.read, self.write = os.openpty()
        self.addCleanup(os.close, self.read)
        self.addCleanup(os.close, self.write)
        self.app = App(interval=15.0, fd=self.read, mode="right", provider=self.provider,
                       state_path=self.root / "active.json", pins_file=self.root / "pins.json")
        self.app.state = ViewState(now=NOW)
        self.order: list[str] = []
        for patcher in (
            mock.patch.object(App, "refresh_data", side_effect=lambda: self.order.append("refresh_data")),
            mock.patch.object(app_mod, "QuotaJob"),  # no thread, no CLI: the tests below decide when the job is done
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.job_cls = app_mod.QuotaJob
        self.job_cls.return_value.done = False

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_cache(self, five_hour_used: int) -> None:
        self.provider.quota_path.write_text(json.dumps({"provider": "claude", "updated_at": int(time.time()),
                                                        "five_hour": {"used_pct": five_hour_used, "resets_at": None}}),
                                            encoding="utf-8")

    def test_r_rereads_at_once_and_starts_the_query_without_waiting_for_it(self) -> None:
        self.job_cls.return_value.start.side_effect = lambda: self.order.append("query started")
        self.app._handle_key("r")
        self.assertEqual(self.order, ["refresh_data", "query started"])  # the re-read comes first, and nothing waits
        self.assertIsNotNone(self.app._quota_job)
        self.assertFalse(self.app._quota_job.done)
        self.assertEqual(self.app.state.message, "refreshing quota…")

    def test_a_second_press_while_the_query_runs_starts_no_other(self) -> None:
        self.app._handle_key("r")
        self.app._handle_key("r")
        self.assertEqual(self.job_cls.call_count, 1)
        self.assertEqual(self.app.state.message, "quota refresh already running")

    def test_a_press_inside_the_interval_reports_the_wait_and_calls_nothing(self) -> None:
        qr.plan([self.provider], time.time())  # a call was just made, from this desk or another
        self.app._handle_key("r")
        self.assertEqual(self.job_cls.call_count, 0)
        self.assertTrue(self.app.state.message.startswith("quota: try again in"), self.app.state.message)

    def test_the_result_is_shown_for_three_seconds_and_the_quota_is_reloaded(self) -> None:
        self.write_cache(71)
        self.app._handle_key("r")
        self.write_cache(20)  # what a successful query leaves in the cache
        self.job_cls.return_value.done = True
        self.job_cls.return_value.outcomes.return_value = [qr.Outcome("claude", qr.OK)]
        self.app._poll_quota()
        self.assertIsNone(self.app._quota_job)
        self.assertEqual(self.app.state.message, "quota refreshed")
        self.assertEqual(self.app.state.quota.five_hour_remaining_pct, 80.0)
        remaining = self.app._notice_until - time.monotonic()
        self.assertTrue(2.0 < remaining <= 3.0, remaining)

    def test_a_failed_query_keeps_the_old_values_and_says_so(self) -> None:
        self.write_cache(71)
        self.app._handle_key("r")
        self.job_cls.return_value.done = True
        self.job_cls.return_value.outcomes.return_value = [qr.Outcome("claude", qr.FAILED)]
        self.app._poll_quota()
        self.assertEqual(self.app.state.message, "quota refresh failed: claude")
        self.assertEqual(self.app.state.quota.five_hour_remaining_pct, 29.0)

    def test_a_cache_written_by_another_pane_or_the_hook_is_picked_up_without_a_refresh(self) -> None:
        self.write_cache(71)
        self.app._poll_quota_file()  # the first pass only records what it saw
        self.write_cache(10)
        self.os_touch(self.provider.quota_path, time.time() + 5)
        self.app._poll_quota_file()
        self.assertEqual(self.app.state.quota.five_hour_remaining_pct, 90.0)
        self.assertEqual(self.order, [])  # no refresh_data: the quota alone was re-read

    def os_touch(self, path: Path, when: float) -> None:
        os.utime(path, (when, when))


if __name__ == "__main__":
    unittest.main()
