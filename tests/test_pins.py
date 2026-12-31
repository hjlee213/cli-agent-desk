"""The shared pins file: its format, a missing or malformed file pinning nothing, flips that keep a malformed file, and
concurrent flips from several desks. Every path is under a temporary directory; no test touches the real config dir."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import pins as pins_mod  # noqa: E402


class PinLifetimeTests(unittest.TestCase):
    """A pin made while its desk runs names that desk's tmux server; the server probe decides on every read."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "cli-agent-desk" / pins_mod.PINS_FILE
        self.servers: dict[str, int | None] = {"desk-a": 100}  # socket -> start time of its running server
        probe = mock.patch.object(pins_mod, "server_started", side_effect=lambda socket: self.servers.get(socket))
        probe.start()
        self.addCleanup(probe.stop)

    def test_a_pin_made_under_a_server_holds_while_that_server_runs(self) -> None:
        self.assertEqual(pins_mod.flip_pin(self.path, "agy", "g1", server="desk-a"), (True, None))
        self.assertEqual(pins_mod.load_pins(self.path), frozenset({("agy", "g1")}))
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["pins"],
                         [{"provider": "agy", "conversation_id": "g1", "tmux_socket": "desk-a", "tmux_started": 100}])

    def test_once_its_server_is_gone_the_pin_counts_as_unpinned_for_every_reader(self) -> None:
        pins_mod.flip_pin(self.path, "agy", "g1", server="desk-a")
        self.servers["desk-a"] = None  # the desk was stopped: nothing was written to the file
        self.assertEqual(pins_mod.load_pins(self.path), frozenset())
        self.assertEqual(pins_mod.load_pins(self.path), frozenset())  # the file is not cleaned up by reading

    def test_a_server_started_again_under_the_same_socket_is_not_the_pinned_one(self) -> None:
        pins_mod.flip_pin(self.path, "agy", "g1", server="desk-a")
        self.servers["desk-a"] = 200
        self.assertEqual(pins_mod.load_pins(self.path), frozenset())

    def test_a_pin_without_a_server_lasts_and_is_not_probed(self) -> None:
        pins_mod.flip_pin(self.path, "claude", "c1")
        self.servers.clear()
        with mock.patch.object(pins_mod, "server_started") as probe:
            self.assertEqual(pins_mod.load_pins(self.path), frozenset({("claude", "c1")}))
        probe.assert_not_called()

    def test_each_socket_is_probed_once_per_read(self) -> None:
        for conv in ("g1", "g2", "g3"):
            pins_mod.flip_pin(self.path, "agy", conv, server="desk-a")
        with mock.patch.object(pins_mod, "server_started", return_value=100) as probe:
            self.assertEqual(len(pins_mod.load_pins(self.path)), 3)
        probe.assert_called_once_with("desk-a")

    def test_pinning_under_a_desk_with_no_running_server_is_refused_and_writes_nothing(self) -> None:
        self.servers["desk-a"] = None
        with self.assertRaises(OSError):
            pins_mod.flip_pin(self.path, "agy", "g1", server="desk-a")
        self.assertFalse(self.path.exists())

    def test_a_pin_of_a_gone_server_is_pinned_again_by_a_flip_and_the_stale_entries_are_dropped(self) -> None:
        pins_mod.flip_pin(self.path, "agy", "old", server="desk-a")
        pins_mod.flip_pin(self.path, "claude", "c1")
        self.servers["desk-a"] = None
        self.servers["desk-b"] = 300
        self.assertEqual(pins_mod.flip_pin(self.path, "agy", "old", server="desk-b"), (True, None))
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["pins"],
                         [{"provider": "agy", "conversation_id": "old", "tmux_socket": "desk-b", "tmux_started": 300},
                          {"provider": "claude", "conversation_id": "c1"}])

    def test_an_old_file_without_lifetime_keys_is_always(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{"pins": [{"provider": "agy", "conversation_id": "g1"}]}', encoding="utf-8")
        self.servers.clear()
        self.assertEqual(pins_mod.load_pins(self.path), frozenset({("agy", "g1")}))

    def test_a_malformed_lifetime_spoils_the_file_like_any_malformed_entry(self) -> None:
        bad = [
            b'{"pins": [{"provider": "agy", "conversation_id": "g1", "tmux_socket": "desk-a"}]}',
            b'{"pins": [{"provider": "agy", "conversation_id": "g1", "tmux_started": 100}]}',
            b'{"pins": [{"provider": "agy", "conversation_id": "g1", "tmux_socket": "", "tmux_started": 100}]}',
            b'{"pins": [{"provider": "agy", "conversation_id": "g1", "tmux_socket": "desk-a", "tmux_started": "100"}]}',
            b'{"pins": [{"provider": "agy", "conversation_id": "g1", "tmux_socket": "desk-a", "tmux_started": true}]}',
        ]
        self.path.parent.mkdir(parents=True)
        for raw in bad:
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                self.assertEqual(pins_mod.load_pins(self.path), frozenset())
                pinned, moved = pins_mod.flip_pin(self.path, "claude", "c1")
                self.assertIsNotNone(moved)
                self.assertEqual(moved.read_bytes(), raw)
                self.assertEqual(pinned, True)


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class RealTmuxPinLifetimeTests(unittest.TestCase):
    """The server probe and the lifetime rule on a real tmux server on a private socket, which the test starts and kills."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": tmp.name, "XDG_CONFIG_HOME": tmp.name, "XDG_CACHE_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TMUX", None)
        self.socket = f"desk-pins-test-{os.getpid()}"
        self.addCleanup(subprocess.run, ["tmux", "-L", self.socket, "kill-server"], capture_output=True, check=False)
        self.path = Path(tmp.name) / "cli-agent-desk" / pins_mod.PINS_FILE

    def start_server(self) -> int:
        subprocess.run(["tmux", "-L", self.socket, "new-session", "-d", "-s", "pins", "sleep 300"], check=True)
        started = pins_mod.server_started(self.socket)
        assert started is not None
        return started

    def stop_server(self) -> None:
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True, check=False)

    def test_the_probe_reports_the_servers_start_time_and_none_once_it_is_stopped(self) -> None:
        self.assertIsNone(pins_mod.server_started(self.socket))
        started = self.start_server()
        self.assertAlmostEqual(started, time.time(), delta=60)
        self.stop_server()
        self.assertIsNone(pins_mod.server_started(self.socket))

    def test_a_pin_made_while_the_server_runs_lasts_until_it_stops_and_an_always_pin_does_not(self) -> None:
        self.start_server()
        pins_mod.flip_pin(self.path, "agy", "tied", server=self.socket)
        pins_mod.flip_pin(self.path, "agy", "kept")
        self.assertEqual(pins_mod.load_pins(self.path), frozenset({("agy", "tied"), ("agy", "kept")}))
        self.stop_server()  # what --kill does
        self.assertEqual(pins_mod.load_pins(self.path), frozenset({("agy", "kept")}))

    def test_a_restarted_server_under_the_same_socket_does_not_revive_the_pin(self) -> None:
        self.start_server()
        pins_mod.flip_pin(self.path, "agy", "tied", server=self.socket)
        self.stop_server()
        time.sleep(1.1)  # start times have one-second resolution
        self.start_server()
        self.assertEqual(pins_mod.load_pins(self.path), frozenset())

    def test_pinning_needs_a_running_server_on_the_socket(self) -> None:
        with self.assertRaises(OSError):
            pins_mod.flip_pin(self.path, "agy", "tied", server=self.socket)
        self.assertFalse(self.path.exists())


class PinsFileTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "cli-agent-desk" / pins_mod.PINS_FILE

    def test_the_path_is_under_the_user_config_dir_and_follows_xdg(self) -> None:
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/xdg/config"}):
            self.assertEqual(pins_mod.pins_path(), Path("/xdg/config/cli-agent-desk/pins.json"))
        self.assertEqual(pins_mod.pins_path(Path("/elsewhere")), Path("/elsewhere/cli-agent-desk/pins.json"))

    def test_a_missing_file_pins_nothing_and_is_not_created_by_reading(self) -> None:
        self.assertEqual(pins_mod.load_pins(self.path), frozenset())
        self.assertFalse(self.path.parent.exists())

    def test_a_flip_pins_then_unpins_and_the_file_holds_the_pins_in_order(self) -> None:
        self.assertEqual(pins_mod.flip_pin(self.path, "claude", "c2"), (True, None))
        self.assertEqual(pins_mod.flip_pin(self.path, "agy", "g1"), (True, None))
        self.assertEqual(pins_mod.load_pins(self.path), frozenset({("claude", "c2"), ("agy", "g1")}))
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data, {"pins": [{"provider": "agy", "conversation_id": "g1"},
                                         {"provider": "claude", "conversation_id": "c2"}]})
        self.assertEqual(pins_mod.flip_pin(self.path, "claude", "c2"), (False, None))
        self.assertEqual(pins_mod.load_pins(self.path), frozenset({("agy", "g1")}))

    def test_the_same_id_under_another_provider_is_another_pin(self) -> None:
        pins_mod.flip_pin(self.path, "claude", "same")
        self.assertEqual(pins_mod.load_pins(self.path), frozenset({("claude", "same")}))
        self.assertNotIn(("agy", "same"), pins_mod.load_pins(self.path))

    def test_malformed_contents_pin_nothing(self) -> None:
        bad = [
            b"{broken",
            b"",
            b"[]",
            b'{"pins": "x"}',
            b'{"pins": [1]}',
            b'{"pins": [{"provider": "claude"}]}',
            b'{"pins": [{"provider": "claude", "conversation_id": ""}]}',
            b'{"pins": [{"provider": "claude", "conversation_id": "ok"}, {"provider": 3, "conversation_id": "x"}]}',
            b"\xff\xfe not utf-8",
        ]
        self.path.parent.mkdir(parents=True)
        for raw in bad:
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                self.assertEqual(pins_mod.load_pins(self.path), frozenset())

    def test_a_flip_on_a_malformed_file_keeps_its_bytes_aside_and_writes_a_clean_file(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b'{"pins": [{"provider": "claude", "conversation_id": "ok"}, 7]}')  # one bad entry spoils all
        pinned, moved = pins_mod.flip_pin(self.path, "agy", "g1")
        self.assertEqual((pinned, moved is not None), (True, True))
        self.assertEqual(moved.read_bytes(), b'{"pins": [{"provider": "claude", "conversation_id": "ok"}, 7]}')
        self.assertEqual(pins_mod.load_pins(self.path), frozenset({("agy", "g1")}))
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()),
                         sorted([pins_mod.PINS_FILE, moved.name, pins_mod.PINS_FILE + ".lock"]))

    def test_each_malformed_file_moved_aside_keeps_its_own_copy(self) -> None:
        self.path.parent.mkdir(parents=True)
        kept = []
        for raw in (b"{first", b"{second"):
            self.path.write_bytes(raw)
            kept.append(pins_mod.flip_pin(self.path, "claude", "c1")[1])
        self.assertEqual(len({p.name for p in kept}), 2)
        self.assertEqual([p.read_bytes() for p in kept], [b"{first", b"{second"])

    def test_an_unreadable_file_is_not_overwritten(self) -> None:
        self.path.mkdir(parents=True)  # a directory where the file should be: reading it fails
        with self.assertRaises(OSError):
            pins_mod.flip_pin(self.path, "claude", "c1")
        self.assertTrue(self.path.is_dir())
        self.assertEqual(pins_mod.load_pins(self.path), frozenset())

    def test_concurrent_flips_from_several_desks_lose_no_change_and_never_crash(self) -> None:
        errors: list[BaseException] = []

        def desk(index: int) -> None:
            try:
                for n in range(5):
                    pins_mod.flip_pin(self.path, "claude", f"d{index}-{n}")
            except BaseException as exc:  # noqa: BLE001 - reported below, from the main thread
                errors.append(exc)

        threads = [threading.Thread(target=desk, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(pins_mod.load_pins(self.path)), 40)


if __name__ == "__main__":
    unittest.main()
