"""ClaudeProvider: session index, transcripts and context stats, run state, quota and launch.

Sessions are written as synthetic jsonl in a temporary ``CLAUDE_CONFIG_DIR`` root, so no real
``~/.claude`` data is read. ``tests/fixtures/claude`` is a read-only root with one hand-written
session (format of Claude Code 2.1.303), used by ``ClaudeFixtureTests``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk.models import DEFAULT_WINDOW  # noqa: E402
from cli_agent_desk.providers import DEFAULT_PROVIDER, Provider, get_provider, provider_names  # noqa: E402
from cli_agent_desk.providers import claude as claude_mod  # noqa: E402
from cli_agent_desk.providers.base import RUN_BACKGROUND, RUN_IDLE, RUN_WAITING, LiveSession  # noqa: E402
from cli_agent_desk.providers.claude import AI_USAGE_CACHE, ClaudeProvider, clean_user_text, load_quota  # noqa: E402

SID = "11111111-2222-4333-8444-555555555555"
SID2 = "66666666-7777-4888-8999-aaaaaaaaaaaa"
SID3 = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "claude"
FIXTURE_SID = "5f1c0a52-8a7e-4c1d-9d3e-2b6a7c8d9e01"
TS = "2026-11-30T01:00:00.000Z"
NOW = 1_800_000_000.0


def usage(input_tokens: int = 1, cache_read: int = 0, cache_create: int = 0, output: int = 1) -> dict:
    return {
        "input_tokens": input_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_create,
        "output_tokens": output,
    }


def user_line(text: str | None = None, *, content: object = None, ts: str = TS, cwd: str = "/w/a",
              sid: str = SID, meta: bool = False, sidechain: bool = False) -> dict:
    line = {
        "parentUuid": None,
        "isSidechain": sidechain,
        "type": "user",
        "message": {"role": "user", "content": text if content is None else content},
        "timestamp": ts,
        "cwd": cwd,
        "sessionId": sid,
        "version": "2.1.303",
    }
    if meta:
        line["isMeta"] = True
    return line


def assistant_line(message_id: str, content: list, *, model: str = "claude-sonnet-5-5", usage_: dict | None = None,
                   ts: str = TS, cwd: str = "/w/a", sidechain: bool = False, sid: str = SID) -> dict:
    return {
        "parentUuid": None,
        "isSidechain": sidechain,
        "type": "assistant",
        "message": {
            "id": message_id,
            "role": "assistant",
            "model": model,
            "content": content,
            "usage": usage() if usage_ is None else usage_,
        },
        "timestamp": ts,
        "cwd": cwd,
        "sessionId": sid,
        "version": "2.1.303",
    }


def text(value: str) -> dict:
    return {"type": "text", "text": value}


def thinking() -> dict:
    return {"type": "thinking", "thinking": "reasoning", "signature": "sig"}


def tool(name: str, tool_id: str = "toolu_1") -> dict:
    return {"type": "tool_use", "id": tool_id, "name": name, "input": {}}


def title_line(kind: str, value: str, sid: str = SID) -> dict:
    key = "customTitle" if kind == "custom-title" else "aiTitle"
    return {"type": kind, key: value, "sessionId": sid}


def write_session(root: Path, lines: list, *, sid: str = SID, project: str = "-w-project",
                  filename: str | None = None) -> Path:
    path = root / "projects" / project / (filename or f"{sid}.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for line in lines:
            raw = line if isinstance(line, str) else json.dumps(line, separators=(",", ":"), ensure_ascii=False)
            handle.write(raw + "\n")
    return path


def write_marker(root: Path, pid: int, sid: str, status: str) -> None:
    marker = root / "sessions" / f"{pid}.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"pid": pid, "sessionId": sid, "cwd": "/w/a", "status": status, "updatedAt": 0}),
                      encoding="utf-8")


def write_live(root: Path, name: str, status: object, *, pid: int | None = None, sid: str = SID, **extra: object) -> None:
    """A run marker under any file name; the process it names is this one, so it counts as alive unless ``pid`` says otherwise."""
    marker = root / "sessions" / f"{name}.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    body = {"pid": os.getpid() if pid is None else pid, "sessionId": sid, "status": status, **extra}
    marker.write_text(json.dumps(body), encoding="utf-8")


def dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-I", "-c", "pass"])
    proc.wait()
    return proc.pid


class ProviderTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "claude"
        self.state = base / "state"
        self.quota = base / "quota.json"
        self.provider = ClaudeProvider(claude_dir=self.root, state_dir=self.state, quota_path=self.quota)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class ProtocolAndRegistryTests(ProviderTestCase):
    def test_satisfies_the_provider_protocol(self) -> None:
        self.assertIsInstance(self.provider, Provider)

    def test_registry_returns_the_claude_provider(self) -> None:
        self.assertIn("claude", provider_names())
        self.assertIsInstance(get_provider("claude"), ClaudeProvider)
        self.assertEqual(DEFAULT_PROVIDER, "agy")

    def test_names_and_tmux_identifiers(self) -> None:
        self.assertEqual(self.provider.name, "claude")
        self.assertEqual(self.provider.command, "claude")
        self.assertEqual(
            (self.provider.tmux.socket, self.provider.tmux.session, self.provider.tmux.in_tmux_env,
             self.provider.tmux.new_title, self.provider.tmux.option_prefix),
            ("cli-agent-desk-claude", "claude-desk", "CLI_AGENT_DESK_CLAUDE_IN_TMUX", "new claude session", "claude"),
        )

    def test_bin_name_is_the_claude_launcher(self) -> None:
        self.assertEqual(self.provider.bin_name, "desk-claude")
        self.assertEqual(self.provider.tmux.bin_name, "desk-claude")

    def test_ui_labels_and_window_identity(self) -> None:
        labels = self.provider.labels
        self.assertEqual(
            (labels.provider, labels.quota_title, labels.run_status, labels.cache_read,
             labels.new_session_title),
            ("claude", "Quota (claude.json)", "Run status", "Cache read", "New claude session"),
        )
        self.assertEqual(
            (self.provider.window_title, self.provider.wm_class, self.provider.icon_name),
            ("Claude Desk", "desk-claude", "desk-claude"),
        )
        self.assertFalse(self.provider.needs_discovery)

    def test_default_paths(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            default = ClaudeProvider()
        self.assertEqual(default.claude_dir, Path.home() / ".claude")
        self.assertEqual(default.quota_path, AI_USAGE_CACHE)
        self.assertEqual(default.config_dir.name, "claude")
        self.assertEqual(default.state_dir.name, "claude")

    def test_claude_config_dir_overrides_the_root(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/x/claude-root"}):
            self.assertEqual(ClaudeProvider().claude_dir, Path("/x/claude-root"))

    def test_argv(self) -> None:
        self.assertEqual(self.provider.new_argv(None), ["claude"])
        self.assertEqual(self.provider.new_argv(""), ["claude"])
        self.assertEqual(self.provider.new_argv(SID), ["claude", "--session-id", SID])
        self.assertEqual(self.provider.resume_argv(SID), ["claude", "--resume", SID])

    def test_child_env_drops_the_parent_session_markers_only(self) -> None:
        base = {
            "PATH": "/bin",
            "CLAUDECODE": "1",
            "CLAUDE_CODE_SESSION_ID": SID,
            "CLAUDE_CODE_MESSAGING_TOKEN": "tok",
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            "CLAUDE_CODE_EXECPATH": "/wrapper",
        }
        env = self.provider.child_env(base)
        self.assertEqual(env, {"PATH": "/bin", "CLAUDE_CODE_EXECPATH": "/wrapper"})
        self.assertIn("CLAUDECODE", base)  # the caller's mapping is not modified

    def test_child_env_drops_nested_session_markers_but_keeps_other_claude_vars(self) -> None:
        base = {
            "PATH": "/bin",
            "CLAUDE_CODE_CHILD_SESSION": "1",
            "CLAUDE_CODE_SESSION_ATTENDED": "1",
            "CLAUDE_CODE_MESSAGING_SOCKET": "/tmp/sock",
            "CLAUDE_PID": "4242",
            "CLAUDE_CODE_EXECPATH": "/wrapper",
            "CLAUDE_THEME": "dark",
            "CLAUDE_EFFORT": "high",
            "CLAUDE_NATIVE": "1",
            "CLAUDE_DNS_SHIM": "on",
        }
        env = self.provider.child_env(base)
        self.assertEqual(env, {
            "PATH": "/bin",
            "CLAUDE_CODE_EXECPATH": "/wrapper",
            "CLAUDE_THEME": "dark",
            "CLAUDE_EFFORT": "high",
            "CLAUDE_NATIVE": "1",
            "CLAUDE_DNS_SHIM": "on",
        })

    def test_child_env_defaults_to_the_process_environment(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "KEEP_ME": "yes"}):
            env = self.provider.child_env()
        self.assertNotIn("CLAUDECODE", env)
        self.assertEqual(env["KEEP_ME"], "yes")

    def test_clean_user_text(self) -> None:
        self.assertEqual(clean_user_text("<system-reminder>context</system-reminder>hello   there\n"), "hello there")
        self.assertEqual(clean_user_text("<local-command-caveat>caveat</local-command-caveat>ask"), "ask")
        self.assertEqual(
            clean_user_text("<command-message>review</command-message>\n<command-name>/review</command-name>\n"
                            "<command-args>PR 12</command-args>"),
            "/review PR 12",
        )
        self.assertEqual(clean_user_text("<command-name>clear</command-name><command-args></command-args>"), "/clear")
        self.assertEqual(clean_user_text("<local-command-stdout>Done.</local-command-stdout>"), "Done.")
        self.assertEqual(clean_user_text("<local-command-stdout></local-command-stdout>"), "")
        self.assertEqual(self.provider.clean_user_text("  plain  "), "plain")

    def test_pasted_content_keeps_its_text_even_with_an_attribute_on_the_closing_tag(self) -> None:
        raw = '<pasted_content id="d0f5">first line\nsecond line</pasted_content id="d0f5">'
        self.assertEqual(clean_user_text(raw), "first line second line")
        self.assertEqual(clean_user_text('explain <pasted_content id="a1">x</pasted_content id="a1"> please'),
                         "explain x please")

    def test_bash_input_shows_as_a_bang_prompt(self) -> None:
        self.assertEqual(clean_user_text("<bash-input>git status</bash-input>"), "! git status")
        self.assertEqual(clean_user_text("<bash-input>  ls   -la </bash-input>"), "! ls -la")

    def test_bash_output_is_dropped(self) -> None:
        self.assertEqual(clean_user_text("<bash-stdout>a.txt\nb.txt</bash-stdout><bash-stderr></bash-stderr>"), "")
        self.assertEqual(clean_user_text("<bash-input>ls</bash-input>\n<bash-stdout>a.txt</bash-stdout>"), "! ls")

    def test_wrapped_bash_and_paste_text_drives_the_listing_title(self) -> None:
        write_session(self.root, [
            user_line('<bash-input>make test</bash-input>', sid=SID),
            user_line('<bash-stdout>ok</bash-stdout>', sid=SID, ts="2026-11-30T01:00:01.000Z"),
        ], sid=SID)
        write_session(self.root, [user_line('<pasted_content id="d0f5">review this</pasted_content id="d0f5">', sid=SID2)],
                      sid=SID2)
        by_id = {c.conversation_id: c for c in self.provider.list_conversations()}
        self.assertEqual(by_id[SID].title, "! make test")
        self.assertEqual(by_id[SID2].preview, "review this")


class ListingTests(ProviderTestCase):
    def test_title_precedence(self) -> None:
        # (expected title, session lines for a given session id). Last custom-title > last ai-title > first prompt.
        cases = [
            ("First prompt", lambda s: [user_line("First prompt", sid=s)]),
            ("Only AI", lambda s: [user_line("Second", sid=s), title_line("ai-title", "Only AI", s)]),
            ("New AI", lambda s: [user_line("Third", sid=s), title_line("ai-title", "Old AI", s),
                                  title_line("ai-title", "New AI", s)]),
            ("Custom", lambda s: [user_line("Fourth", sid=s), title_line("custom-title", "Custom", s),
                                  title_line("ai-title", "AI later", s)]),
            ("C2", lambda s: [user_line("Fifth", sid=s), title_line("custom-title", "C1", s),
                              title_line("custom-title", "C2", s)]),
            ("AI fallback", lambda s: [user_line("Sixth", sid=s), title_line("custom-title", "", s),
                                       title_line("ai-title", "AI fallback", s)]),
        ]
        expected = {}
        for title, build in cases:
            sid = str(uuid.uuid4())
            write_session(self.root, build(sid), sid=sid)
            expected[sid] = title
        titles = {conv.conversation_id: conv.title for conv in self.provider.list_conversations()}
        self.assertEqual(titles, expected)

    def test_slash_command_is_the_title_and_preview(self) -> None:
        command = "<command-message>review</command-message><command-name>/review</command-name><command-args>PR 9</command-args>"
        write_session(self.root, [user_line(command)])
        conv = self.provider.list_conversations()[0]
        self.assertEqual((conv.title, conv.preview), ("/review PR 9", "/review PR 9"))

    def test_workspace_is_the_dominant_cwd_with_first_seen_tie_break(self) -> None:
        write_session(self.root, [
            user_line("p", cwd="/w/main", sid=SID),
            assistant_line("m1", [text("a")], cwd="/w/other"),
            assistant_line("m2", [text("b")], cwd="/w/other"),
        ], sid=SID, project="-w-main")
        write_session(self.root, [
            user_line("p", cwd="/w/first", sid=SID2),
            assistant_line("m3", [text("b")], cwd="/w/second", sid=SID2),
        ], sid=SID2, project="-w-first")
        by_id = {conv.conversation_id: conv for conv in self.provider.list_conversations()}
        self.assertEqual(by_id[SID].workspace_path, "/w/other")  # not decoded from the directory name
        self.assertEqual(by_id[SID2].workspace_path, "/w/first")

    def test_step_count_is_the_number_of_distinct_message_ids(self) -> None:
        write_session(self.root, [
            user_line("go"),
            assistant_line("m1", [thinking()]),
            assistant_line("m1", [text("part")]),
            assistant_line("m1", [tool("Read")]),
            assistant_line("m2", [text("next")]),
        ])
        self.assertEqual(self.provider.list_conversations()[0].step_count, 2)

    def test_empty_sessions_and_meta_only_sessions_are_skipped(self) -> None:
        write_session(self.root, [
            {"type": "permission-mode", "permissionMode": "default", "sessionId": SID},
            {"type": "mode", "mode": "normal", "sessionId": SID},
            {"type": "system", "subtype": "info", "content": "started", "sessionId": SID},
            {"type": "last-prompt", "leafUuid": "x", "sessionId": SID},
            {"type": "cost-state", "sessionId": SID, "totalCostUSD": 0},
        ], sid=SID)
        write_session(self.root, [user_line("hidden", meta=True)], sid=SID2)
        self.assertEqual(self.provider.list_conversations(), [])

    def test_subagent_and_non_uuid_files_are_ignored(self) -> None:
        write_session(self.root, [user_line("visible")], sid=SID)
        subagent = self.root / "projects" / "-w-project" / SID / "subagents" / "agent-1.jsonl"
        subagent.parent.mkdir(parents=True)
        subagent.write_text(json.dumps(user_line("subagent prompt", sidechain=True)) + "\n", encoding="utf-8")
        write_session(self.root, [user_line("not a session")], filename="notes.jsonl")
        conversations = self.provider.list_conversations()
        self.assertEqual([conv.conversation_id for conv in conversations], [SID])

    def test_malformed_and_unknown_lines_are_skipped(self) -> None:
        write_session(self.root, [
            "this is not json",
            "[1, 2, 3]",
            {"type": "some-future-type", "payload": {"x": 1}},
            {"type": "user", "message": "not a dict"},
            {"type": "assistant", "message": {"content": "oops", "usage": "bad"}},
            user_line("Still listed"),
            {"type": "assistant", "message": {"id": "m-ok", "content": [text("ok")], "usage": usage()}},
            "{\"type\":\"user\",\"message\":",  # truncated line
        ])
        conv = self.provider.list_conversations()[0]
        self.assertEqual((conv.title, conv.step_count), ("Still listed", 1))

    def test_limit_keeps_the_newest_sessions(self) -> None:
        for offset, sid in enumerate((SID, SID2, SID3)):
            write_session(self.root, [user_line(f"prompt {offset}", sid=sid, ts=f"2026-12-01T00:00:0{offset}Z")], sid=sid)
        ids = [conv.conversation_id for conv in self.provider.list_conversations(limit=2)]
        self.assertEqual(ids, [SID3, SID2])

    def test_last_modified_time_falls_back_to_the_file_mtime_without_message_times(self) -> None:
        line = user_line("x")
        del line["timestamp"]
        path = write_session(self.root, [line])
        os.utime(path, (1_800_000_000, 1_800_000_000))
        conv = self.provider.list_conversations()[0]
        self.assertEqual(conv.last_modified_time, datetime.fromtimestamp(1_800_000_000, tz=timezone.utc))
        self.assertEqual(conv.project_id, "-w-project")

    def test_last_modified_time_is_the_last_message_not_the_file_mtime(self) -> None:
        path = write_session(self.root, [
            user_line("x", ts="2026-12-01T11:00:00.000Z"),
            assistant_line("msg_a", [text("done")], ts="2026-12-01T11:46:57.484Z"),
            user_line("side", ts="2026-12-05T00:00:00.000Z", sidechain=True),
            {"type": "last-prompt", "lastPrompt": "x", "sessionId": SID},  # appended on open and close
        ])
        os.utime(path, (1_800_000_000, 1_800_000_000))
        conv = self.provider.list_conversations()[0]
        self.assertEqual(conv.last_modified_time, datetime(2026, 12, 1, 11, 46, 57, 484000, tzinfo=timezone.utc))

    def test_reopening_a_session_does_not_reorder_the_list(self) -> None:
        older = write_session(self.root, [user_line("older", ts="2026-12-01T01:00:00Z", sid=SID)], sid=SID)
        newer = write_session(self.root, [user_line("newer", ts="2026-12-01T02:00:00Z", sid=SID2)], sid=SID2)
        os.utime(newer, (1_700_000_000, 1_700_000_000))
        os.utime(older, (1_700_000_100, 1_700_000_100))  # opened and closed after the newer one was written
        self.assertEqual([c.title for c in self.provider.list_conversations()], ["newer", "older"])


class RunningStateTests(ProviderTestCase):
    def test_busy_marker_with_a_live_pid_is_running(self) -> None:
        write_session(self.root, [user_line("work")])
        write_marker(self.root, os.getpid(), SID, "busy")
        conv = self.provider.list_conversations()[0]
        self.assertTrue(conv.is_running)
        self.assertIn("RUNNING", conv.status)
        self.assertEqual(self.provider.running_ids(), {SID})

    def test_idle_marker_with_a_live_pid_is_not_running(self) -> None:
        write_session(self.root, [user_line("work")])
        write_marker(self.root, os.getpid(), SID, "idle")
        self.assertFalse(self.provider.list_conversations()[0].is_running)
        self.assertEqual(self.provider.running_ids(), set())

    def test_busy_marker_with_a_dead_pid_is_not_running(self) -> None:
        write_session(self.root, [user_line("work")])
        write_marker(self.root, dead_pid(), SID, "busy")
        self.assertFalse(self.provider.list_conversations()[0].is_running)
        self.assertEqual(self.provider.running_ids(), set())

    def test_a_shell_marker_is_a_background_run_state_not_busy_or_waiting(self) -> None:
        write_session(self.root, [user_line("work")])
        write_marker(self.root, os.getpid(), SID, "shell")  # Claude Code: idle, with a background shell running
        conv = self.provider.list_conversations()[0]
        self.assertTrue(conv.is_alive)
        self.assertTrue(conv.is_background)
        self.assertFalse(conv.is_running)
        self.assertFalse(conv.is_waiting)
        self.assertEqual(conv.status, "CLAUDE_RUN_STATUS_BACKGROUND")
        self.assertIsNone(conv.waiting_for)
        self.assertEqual(self.provider.running_ids(), set())
        self.assertEqual(self.provider.live_states()[SID].status, RUN_BACKGROUND)

    def test_an_idle_marker_is_not_a_background_run_state(self) -> None:
        write_session(self.root, [user_line("work")])
        write_marker(self.root, os.getpid(), SID, "idle")
        conv = self.provider.list_conversations()[0]
        self.assertFalse(conv.is_background)
        self.assertEqual(conv.status, "CLAUDE_RUN_STATUS_IDLE")
        self.assertEqual(self.provider.live_states()[SID].status, RUN_IDLE)

    def test_missing_marker_is_not_running(self) -> None:
        write_session(self.root, [user_line("work")])
        self.assertFalse(self.provider.list_conversations()[0].is_running)
        self.assertEqual(self.provider.running_ids(), set())

    def test_pid_alive_rules(self) -> None:
        self.assertTrue(claude_mod.pid_alive(os.getpid()))
        self.assertFalse(claude_mod.pid_alive(0))
        self.assertFalse(claude_mod.pid_alive(-1))
        self.assertFalse(claude_mod.pid_alive(True))
        self.assertFalse(claude_mod.pid_alive("123"))
        self.assertFalse(claude_mod.pid_alive(dead_pid()))
        with mock.patch.object(claude_mod.os, "kill", side_effect=PermissionError):
            self.assertTrue(claude_mod.pid_alive(4242))


class LiveSessionTests(ProviderTestCase):
    def test_a_waiting_marker_says_what_it_waits_for_and_when_it_started(self) -> None:
        write_live(self.root, "w", "waiting", waitingFor="permission prompt", statusUpdatedAt=1_800_000_123_456)
        self.assertEqual(
            claude_mod.live_sessions(self.root),
            {SID: LiveSession(RUN_WAITING, "permission prompt", 1_800_000_123.456, os.getpid())},
        )

    def test_the_waiting_reason_is_kept_only_for_the_two_known_reasons_while_waiting(self) -> None:
        write_live(self.root, "a", "waiting", waitingFor="input needed", sid="a")
        write_live(self.root, "b", "busy", waitingFor="input needed", sid="b")
        write_live(self.root, "c", "waiting", waitingFor="made up", sid="c")
        live = claude_mod.live_sessions(self.root)
        self.assertEqual(live["a"].waiting_for, "input needed")
        self.assertIsNone(live["b"].waiting_for)
        self.assertIsNone(live["c"].waiting_for)

    def test_an_unknown_status_reads_as_idle(self) -> None:
        write_live(self.root, "p", "paused")
        self.assertEqual(claude_mod.live_sessions(self.root), {SID: LiveSession(RUN_IDLE, None, None, os.getpid())})

    def test_a_mistyped_or_missing_status_time_is_none(self) -> None:
        for name, value in (("string", "123"), ("bool", True), ("list", [1])):
            write_live(self.root, name, "idle", sid=name, statusUpdatedAt=value)
        write_live(self.root, "missing", "idle", sid="missing")
        (self.root / "sessions" / "nan.json").write_text(
            f'{{"pid": {os.getpid()}, "sessionId": "nan", "status": "idle", "statusUpdatedAt": NaN}}', encoding="utf-8")
        live = claude_mod.live_sessions(self.root)
        self.assertEqual({sid: state.status_since for sid, state in live.items()},
                         {"string": None, "bool": None, "list": None, "missing": None, "nan": None})

    def test_markers_without_a_usable_status_session_or_live_process_are_skipped(self) -> None:
        write_live(self.root, "number", 5, sid="number")
        (self.root / "sessions" / "nosession.json").write_text(
            json.dumps({"pid": os.getpid(), "status": "idle"}), encoding="utf-8")
        write_live(self.root, "dead", "busy", pid=dead_pid(), sid="dead")
        self.assertEqual(claude_mod.live_sessions(self.root), {})

    def test_busy_session_ids_still_lists_only_the_busy_ones(self) -> None:
        write_live(self.root, "b", "busy", sid=SID)
        write_live(self.root, "w", "waiting", sid=SID2)
        write_live(self.root, "i", "idle", sid=SID3)
        self.assertEqual(claude_mod.busy_session_ids(self.root), {SID})
        self.assertEqual(self.provider.running_ids(), {SID})

    def test_a_waiting_session_lists_as_waiting_and_not_running(self) -> None:
        write_session(self.root, [user_line("work")])
        write_live(self.root, "w", "waiting", waitingFor="input needed")
        conv = self.provider.list_conversations()[0]
        self.assertEqual(conv.status, claude_mod.WAITING_STATUS)
        self.assertTrue(conv.is_waiting)
        self.assertFalse(conv.is_running)
        self.assertEqual(conv.waiting_for, "input needed")
        self.assertTrue(conv.is_alive)

    def test_a_session_without_a_waiting_marker_is_not_waiting(self) -> None:
        write_session(self.root, [user_line("work")])
        conv = self.provider.list_conversations()[0]
        self.assertFalse(conv.is_waiting)
        self.assertIsNone(conv.waiting_for)
        self.assertFalse(conv.is_alive)

    def test_an_idle_session_with_a_live_process_is_alive_but_not_running(self) -> None:
        write_session(self.root, [user_line("work")])
        write_live(self.root, "i", "idle")
        conv = self.provider.list_conversations()[0]
        self.assertTrue(conv.is_alive)
        self.assertFalse(conv.is_running)
        self.assertFalse(conv.is_waiting)

    def test_the_provider_exposes_the_same_live_view_and_reports_status_times(self) -> None:
        write_live(self.root, "b", "busy", statusUpdatedAt=1000)
        self.assertEqual(self.provider.live_states(), claude_mod.live_sessions(self.root))
        self.assertTrue(self.provider.reports_status_since)

    def test_live_stamp_moves_when_a_marker_is_created_rewritten_or_removed(self) -> None:
        self.assertEqual(self.provider.live_stamp(), (None,))  # no sessions directory yet
        write_live(self.root, "a", "idle")
        created = self.provider.live_stamp()
        self.assertEqual(self.provider.live_stamp(), created)  # nothing changed since
        write_live(self.root, "a", "waiting", waitingFor="input needed")  # a longer body, so the size moves
        rewritten = self.provider.live_stamp()
        self.assertNotEqual(rewritten, created)
        marker = self.root / "sessions" / "a.json"
        later = marker.stat().st_mtime_ns + 10**9
        os.utime(marker, ns=(later, later))  # same size, new mtime only
        touched = self.provider.live_stamp()
        self.assertNotEqual(touched, rewritten)
        marker.unlink()
        self.assertNotEqual(self.provider.live_stamp(), touched)


class IndexCacheTests(ProviderTestCase):
    def test_unchanged_files_are_reused_and_changed_files_are_reparsed(self) -> None:
        path_a = write_session(self.root, [user_line("alpha")], sid=SID)
        write_session(self.root, [user_line("beta")], sid=SID2)
        index_file = self.provider.index_path
        with mock.patch.object(claude_mod, "_scan_session", wraps=claude_mod._scan_session) as scan:
            self.provider.list_conversations()
            self.assertEqual(scan.call_count, 2)
            self.assertTrue(index_file.is_file())

            self.provider.list_conversations()
            self.assertEqual(scan.call_count, 2)  # nothing changed: no file parsed

            with path_a.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"type": "ai-title", "aiTitle": "Renamed", "sessionId": SID}) + "\n")
            titles = {conv.conversation_id: conv.title for conv in self.provider.list_conversations()}
            self.assertEqual(scan.call_count, 3)  # only the changed file
        self.assertEqual(titles[SID], "Renamed")
        self.assertEqual(titles[SID2], "beta")

    def test_deleted_sessions_are_dropped_from_the_index(self) -> None:
        write_session(self.root, [user_line("alpha")], sid=SID)
        gone = write_session(self.root, [user_line("beta")], sid=SID2)
        self.provider.list_conversations()
        gone.unlink()
        self.assertEqual([c.conversation_id for c in self.provider.list_conversations()], [SID])
        stored = json.loads(self.provider.index_path.read_text(encoding="utf-8"))
        self.assertEqual(list(stored["files"]), [f"projects/-w-project/{SID}.jsonl"])

    def test_corrupt_index_is_rebuilt(self) -> None:
        write_session(self.root, [user_line("alpha")], sid=SID)
        self.state.mkdir(parents=True)
        self.provider.index_path.write_text("{not json", encoding="utf-8")
        self.assertEqual([c.title for c in self.provider.list_conversations()], ["alpha"])

    def test_unwritable_index_does_not_break_the_listing(self) -> None:
        write_session(self.root, [user_line("alpha")], sid=SID)
        with mock.patch.object(claude_mod, "atomic_write_json", side_effect=OSError("read-only")):
            self.assertEqual([c.title for c in self.provider.list_conversations()], ["alpha"])

    def test_scan_of_a_missing_file_returns_none(self) -> None:
        self.assertIsNone(claude_mod._scan_session(self.root / "nope.jsonl"))

    def test_each_config_dir_keeps_its_own_index_file(self) -> None:
        # Regression: every claude root used to write state_dir/index.json, so switching CLAUDE_CONFIG_DIR
        # overwrote the default root's index with a smaller one.
        write_session(self.root, [user_line("alpha")], sid=SID)
        other_root = self.root.parent / "other-claude"
        write_session(other_root, [user_line("beta")], sid=SID2)
        other = ClaudeProvider(claude_dir=other_root, state_dir=self.state, quota_path=self.quota)
        self.assertNotEqual(self.provider.index_path, other.index_path)
        self.assertEqual(self.provider.index_path.parent, self.state)
        self.provider.list_conversations()
        before = self.provider.index_path.read_bytes()
        self.assertEqual([c.title for c in other.list_conversations()], ["beta"])
        self.assertEqual(self.provider.index_path.read_bytes(), before)
        self.assertEqual([c.title for c in self.provider.list_conversations()], ["alpha"])

    def test_default_root_keeps_the_plain_index_name(self) -> None:
        default = ClaudeProvider(claude_dir=Path.home() / ".claude", state_dir=self.state, quota_path=self.quota)
        self.assertEqual(default.index_path, self.state / "index.json")
        self.assertEqual(self.provider.index_path.parent, self.state)
        self.assertNotEqual(self.provider.index_path.name, "index.json")

    def test_index_recorded_for_another_root_is_discarded(self) -> None:
        path = write_session(self.root, [user_line("alpha")], sid=SID)
        st = path.stat()
        forged = {
            "version": claude_mod.INDEX_VERSION,
            "root": "/some/other/claude",
            "files": {f"projects/-w-project/{SID}.jsonl": {
                "mtime_ns": st.st_mtime_ns, "size": st.st_size, "custom_title": "", "ai_title": "",
                "first_prompt": "BOGUS", "steps": 0, "cwds": {}, "last_active": 0,
            }},
        }
        self.state.mkdir(parents=True)
        self.provider.index_path.write_text(json.dumps(forged), encoding="utf-8")
        self.assertEqual([c.title for c in self.provider.list_conversations()], ["alpha"])
        stored = json.loads(self.provider.index_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["root"], claude_mod._root_key(self.root))

    def test_version_one_index_is_rebuilt(self) -> None:
        path = write_session(self.root, [user_line("alpha")], sid=SID)
        st = path.stat()
        old = {
            "version": 1,
            "files": {f"projects/-w-project/{SID}.jsonl": {
                "mtime_ns": st.st_mtime_ns, "size": st.st_size, "custom_title": "", "ai_title": "",
                "first_prompt": "BOGUS", "steps": 0, "cwds": {}, "last_active": 0,
            }},
        }
        self.state.mkdir(parents=True)
        self.provider.index_path.write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual([c.title for c in self.provider.list_conversations()], ["alpha"])


class TranscriptTests(ProviderTestCase):
    def test_messages_are_in_order_and_streamed_replies_are_merged(self) -> None:
        write_session(self.root, [
            user_line("Please fix it"),
            assistant_line("msg_a", [thinking()]),
            assistant_line("msg_a", [text("Looking")]),
            assistant_line("msg_a", [text("Looking at it"), tool("Edit")]),
            user_line(content=[{"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}]),
            assistant_line("msg_b", [text("Done")]),
            user_line("Thanks"),
            assistant_line("msg_c", [tool("Bash", "toolu_9")]),
        ])
        messages, _ = self.provider.load_transcript(SID)
        self.assertEqual(
            [(m.role, m.text, m.tool_names) for m in messages],
            [
                ("user", "Please fix it", ()),
                ("assistant", "Looking\nLooking at it", ("Edit",)),
                ("assistant", "Done", ()),
                ("user", "Thanks", ()),
                ("tool", "", ("Bash",)),
            ],
        )

    def test_sidechain_meta_and_repeated_blocks_are_not_shown(self) -> None:
        write_session(self.root, [
            user_line("visible question"),
            user_line("<system-reminder>hidden</system-reminder>", meta=True),
            assistant_line("msg_x", [text("SIDECHAIN TEXT")], sidechain=True),
            assistant_line("msg_d", [text("same")]),
            assistant_line("msg_d", [text("same")]),
        ])
        messages, _ = self.provider.load_transcript(SID)
        self.assertEqual([m.text for m in messages], ["visible question", "same"])

    def test_max_messages_keeps_the_last_ones(self) -> None:
        write_session(self.root, [user_line(f"q{i}") for i in range(5)])
        messages, _ = claude_mod.load_transcript(SID, self.root, max_messages=2)
        self.assertEqual([m.text for m in messages], ["q3", "q4"])

    def test_context_stats_use_the_last_real_usage_including_cache_creation(self) -> None:
        write_session(self.root, [
            user_line("q1"),
            assistant_line("m1", [text("a1")], usage_=usage(10, 100, 50, 7)),
            user_line("q2"),
            assistant_line("m2", [text("a2")], usage_=usage(1)),
            assistant_line("m2", [text("a2 done")], usage_=usage(4, 8, 2, 9)),
        ])
        _, stats = self.provider.load_transcript(SID)
        self.assertTrue(stats.has_data)
        self.assertEqual(stats.model, "claude-sonnet-5-5")
        self.assertEqual((stats.input_tokens, stats.cache_read_tokens, stats.output_tokens), (4, 8, 9))
        self.assertEqual(stats.context_tokens, 4 + 8 + 2)
        self.assertEqual(stats.estimated_window, DEFAULT_WINDOW)
        self.assertAlmostEqual(stats.usage_pct, 14 / DEFAULT_WINDOW * 100)
        self.assertEqual(stats.turn_count, 2)

    def test_synthetic_model_is_ignored_for_model_and_usage(self) -> None:
        write_session(self.root, [
            user_line("q"),
            assistant_line("m1", [text("real")], model="claude-sonnet-5-5", usage_=usage(20, 0, 0, 3)),
            assistant_line("m2", [text("notice")], model="<synthetic>", usage_=usage(0, 0, 0, 0)),
        ])
        _, stats = self.provider.load_transcript(SID)
        self.assertEqual(stats.model, "claude-sonnet-5-5")
        self.assertEqual(stats.context_tokens, 20)

    def test_window_comes_from_the_model_catalog_by_exact_id(self) -> None:
        catalog_dir = self.root / "cache" / "model-catalog"
        catalog_dir.mkdir(parents=True)
        (catalog_dir / "c.json").write_text(json.dumps({"catalog": {"config": {"models": [
            {"id": "claude-haiku-4-5-20251001", "runtime": {"max_input_tokens": 200000}},
            {"id": "claude-sonnet-5-5", "runtime": {"max_input_tokens": 1000000}},
        ]}}}), encoding="utf-8")
        write_session(self.root, [user_line("q"), assistant_line("m1", [text("a")], model="claude-haiku-4-5-20251001",
                                                                 usage_=usage(100, 0, 0, 1))])
        _, stats = self.provider.load_transcript(SID)
        self.assertEqual(stats.estimated_window, 200_000)
        self.assertAlmostEqual(stats.usage_pct, 0.05)

    def test_unknown_models_fall_back_to_one_million_never_a_prefix_rule(self) -> None:
        write_session(self.root, [user_line("q"), assistant_line("m1", [text("a")], model="claude-haiku-4-5-99999999")])
        _, stats = self.provider.load_transcript(SID)
        self.assertEqual(stats.estimated_window, 1_000_000)
        self.assertTrue(stats.has_data)

    def test_missing_or_invalid_session_ids_give_empty_results(self) -> None:
        messages, stats = self.provider.load_transcript(SID)
        self.assertEqual((messages, stats.has_data), ([], False))
        self.assertIsNone(self.provider.transcript_stamp(SID))
        for bad in ("../etc/passwd", "", "not-a-uuid"):
            messages, stats = self.provider.load_transcript(bad)
            self.assertEqual((messages, stats.has_data), ([], False))
            self.assertIsNone(self.provider.transcript_stamp(bad))

    def test_transcript_stamp_is_mtime_and_size(self) -> None:
        path = write_session(self.root, [user_line("q")])
        st = path.stat()
        self.assertEqual(self.provider.transcript_stamp(SID), (st.st_mtime_ns, st.st_size))


class StatsOnlyTests(ProviderTestCase):
    FILLER = "filler " * 150  # about 1 KB per line

    def _big_session(self, head: list, tail: list) -> Path:
        lines = list(head) + [user_line(self.FILLER, ts="2026-11-30T02:00:00.000Z") for _ in range(300)] + list(tail)
        path = write_session(self.root, lines)
        self.assertGreater(path.stat().st_size, claude_mod.TAIL_BYTES)
        return path

    def test_tail_read_gives_the_stats_without_a_full_scan(self) -> None:
        catalog_dir = self.root / "cache" / "model-catalog"
        catalog_dir.mkdir(parents=True)
        (catalog_dir / "c.json").write_text(json.dumps({"catalog": {"config": {"models": [
            {"id": "claude-haiku-4-5-20251001", "runtime": {"max_input_tokens": 200000}},
        ]}}}), encoding="utf-8")
        self._big_session(
            [assistant_line("m_old", [text("old")], usage_=usage(4))],
            [assistant_line("m_new", [text("new")], model="claude-haiku-4-5-20251001", usage_=usage(7, 700, 70, 9))],
        )
        with mock.patch.object(claude_mod, "_scan_transcript", wraps=claude_mod._scan_transcript) as scan:
            messages, stats = self.provider.load_transcript(SID, stats_only=True)
        self.assertEqual(messages, [])
        self.assertEqual((stats.input_tokens, stats.cache_read_tokens, stats.output_tokens), (7, 700, 9))
        self.assertEqual(stats.context_tokens, 777)
        self.assertEqual(stats.estimated_window, 200_000)
        self.assertAlmostEqual(stats.usage_pct, 777 / 200_000 * 100)
        self.assertEqual(scan.call_count, 1)
        self.assertIsInstance(scan.call_args[0][0], list)  # the tail lines, not a file handle

    def test_falls_back_to_a_full_read_when_the_tail_has_no_usage(self) -> None:
        self._big_session([assistant_line("m_old", [text("old")], usage_=usage(4, 6, 0, 2))], [])
        with mock.patch.object(claude_mod, "_scan_transcript", wraps=claude_mod._scan_transcript) as scan:
            messages, stats = self.provider.load_transcript(SID, stats_only=True)
        self.assertEqual(messages, [])
        self.assertEqual(stats.context_tokens, 10)
        self.assertEqual(scan.call_count, 2)
        self.assertNotIsInstance(scan.call_args[0][0], list)  # the full file was streamed

    def test_small_files_are_read_whole_and_stats_match_the_full_read(self) -> None:
        write_session(self.root, [user_line("q"), assistant_line("m1", [text("a")], usage_=usage(3, 4, 5, 6))])
        _, tail_stats = self.provider.load_transcript(SID, stats_only=True)
        _, full_stats = self.provider.load_transcript(SID)
        self.assertEqual(tail_stats, full_stats)


class QuotaTests(ProviderTestCase):
    def _write(self, data: object) -> None:
        self.quota.write_text(json.dumps(data), encoding="utf-8")

    def test_used_percentages_map_to_remaining(self) -> None:
        self._write({
            "updated_at": int(NOW) - 60, "model": "claude-sonnet-5-5",
            "five_hour": {"used_pct": 8, "resets_at": int(NOW) + 3600},
            "seven_day": {"used_pct": 26, "resets_at": int(NOW) + 86400},
        })
        quota = load_quota(self.quota, now=NOW)
        self.assertEqual((quota.five_hour_remaining_pct, quota.weekly_remaining_pct), (92.0, 74.0))
        self.assertEqual(quota.model, "claude-sonnet-5-5")
        self.assertEqual(quota.updated_at, datetime.fromtimestamp(NOW - 60, tz=timezone.utc))
        self.assertEqual(self.provider.load_quota().five_hour_remaining_pct, 92.0)

    def test_an_expired_window_counts_as_unused(self) -> None:
        self._write({
            "five_hour": {"used_pct": 90, "resets_at": int(NOW) - 1},
            "seven_day": {"used_pct": 26, "resets_at": int(NOW) + 86400},
        })
        quota = load_quota(self.quota, now=NOW)
        self.assertEqual((quota.five_hour_remaining_pct, quota.weekly_remaining_pct), (100.0, 74.0))

    def test_null_values_become_none(self) -> None:
        self._write({
            "updated_at": None,
            "model": None,
            "five_hour": {"used_pct": None, "resets_at": int(NOW) + 3600},
            "seven_day": {"used_pct": 26, "resets_at": None},
        })
        quota = load_quota(self.quota, now=NOW)
        self.assertIsNone(quota.five_hour_remaining_pct)
        self.assertEqual(quota.weekly_remaining_pct, 74.0)  # a null resets_at keeps the used value
        self.assertIsNone(quota.updated_at)
        self.assertIsNone(quota.model)

    def test_no_usable_window_gives_none(self) -> None:
        self._write({"five_hour": {"used_pct": None, "resets_at": None}, "seven_day": None})
        self.assertIsNone(load_quota(self.quota, now=NOW))

    def test_usage_is_clamped_to_the_percentage_range(self) -> None:
        self._write({"five_hour": {"used_pct": 120, "resets_at": int(NOW) + 1}})
        self.assertEqual(load_quota(self.quota, now=NOW).five_hour_remaining_pct, 0.0)

    def test_missing_invalid_or_non_object_files_give_none(self) -> None:
        self.assertIsNone(load_quota(self.quota, now=NOW))
        self.quota.write_text("{broken", encoding="utf-8")
        self.assertIsNone(load_quota(self.quota, now=NOW))
        self._write(["not", "an", "object"])
        self.assertIsNone(load_quota(self.quota, now=NOW))


class ContextWindowCatalogTests(ProviderTestCase):
    def test_catalog_models_without_a_positive_window_are_skipped(self) -> None:
        catalog_dir = self.root / "cache" / "model-catalog"
        catalog_dir.mkdir(parents=True)
        (catalog_dir / "bad.json").write_text("{nope", encoding="utf-8")
        (catalog_dir / "c.json").write_text(json.dumps({"catalog": {"config": {"models": [
            {"id": "m-zero", "runtime": {"max_input_tokens": 0}},
            {"id": "m-bool", "runtime": {"max_input_tokens": True}},
            {"id": "m-ok", "runtime": {"max_input_tokens": 300000}},
            "junk",
        ]}}}), encoding="utf-8")
        self.assertEqual(claude_mod.load_model_windows(self.root), {"m-ok": 300_000})


class FixtureTests(unittest.TestCase):
    """The checked-in synthetic session, read through a temporary index so the fixture tree stays untouched."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.provider = ClaudeProvider(claude_dir=FIXTURE_ROOT, state_dir=Path(self._tmp.name) / "state",
                                       quota_path=FIXTURE_ROOT / "quota-claude.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_listing_skips_subagents_and_reads_the_fixture_session(self) -> None:
        conversations = self.provider.list_conversations()
        self.assertEqual([c.conversation_id for c in conversations], [FIXTURE_SID])
        conv = conversations[0]
        self.assertEqual(conv.title, "Widget report summary")
        self.assertEqual(conv.preview, "Fixture prompt: summarize the widget report")
        self.assertEqual(conv.workspace_path, "/fixture/app")
        self.assertEqual(conv.step_count, 3)

    def test_transcript_and_stats(self) -> None:
        messages, stats = self.provider.load_transcript(FIXTURE_SID)
        self.assertEqual([m.role for m in messages], ["user", "tool", "assistant", "assistant"])
        self.assertEqual(messages[1].tool_names, ("Read",))
        self.assertEqual(stats.model, "claude-sonnet-5-5")
        self.assertEqual((stats.input_tokens, stats.cache_read_tokens, stats.context_tokens), (5, 1200, 1505))
        self.assertEqual(stats.estimated_window, 1_000_000)
        self.assertEqual(stats.turn_count, 1)
        self.assertEqual(stats.last_turn_at, datetime(2026, 11, 30, 1, 0, 5, tzinfo=timezone.utc))

    def test_quota(self) -> None:
        quota = load_quota(FIXTURE_ROOT / "quota-claude.json", now=NOW)
        self.assertEqual((quota.five_hour_remaining_pct, quota.weekly_remaining_pct), (92.0, 74.0))


class DuplicateProcessTests(unittest.TestCase):
    def test_the_busier_of_two_processes_on_one_conversation_wins_in_either_file_order(self) -> None:
        for first, second in (("busy", "idle"), ("idle", "busy")):
            with tempfile.TemporaryDirectory() as tmp:
                sessions = Path(tmp) / "sessions"
                sessions.mkdir()
                for name, status in (("1", first), ("2", second)):
                    record = {"sessionId": "s", "status": status, "pid": os.getpid()}
                    (sessions / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")
                self.assertEqual(claude_mod.live_sessions(Path(tmp))["s"].status, "busy")


if __name__ == "__main__":
    unittest.main()
