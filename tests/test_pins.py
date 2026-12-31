"""The shared pins file: its format, a missing or malformed file pinning nothing, flips that keep a malformed file, and
concurrent flips from several desks. Every path is under a temporary directory; no test touches the real config dir."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk import pins as pins_mod  # noqa: E402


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
