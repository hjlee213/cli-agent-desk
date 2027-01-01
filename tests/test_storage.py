"""Shared JSON writer: a symlink is written through, so the link is kept. Runs under temporary directories only."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_agent_desk._storage import atomic_write_json  # noqa: E402


class AtomicWriteJsonTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_a_plain_file_is_replaced_and_no_temp_file_is_left(self) -> None:
        path = self.dir / "cache" / "state.json"
        atomic_write_json(path, {"a": 1}, prefix=".state-")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"a": 1})
        self.assertEqual([entry.name for entry in path.parent.iterdir()], ["state.json"])

    def test_a_symlink_is_written_through_and_stays_a_link(self) -> None:
        dotfiles = self.dir / "dotfiles"
        dotfiles.mkdir()
        target = dotfiles / "settings.json"
        target.write_text('{"old": true}\n', encoding="utf-8")
        link = self.dir / "home" / "settings.json"
        link.parent.mkdir()
        os.symlink(target, link)
        atomic_write_json(link, {"new": True}, prefix=".settings-")
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), str(target))
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"new": True})
        self.assertEqual(sorted(entry.name for entry in dotfiles.iterdir()), ["settings.json"])

    def test_a_dangling_symlink_creates_its_target(self) -> None:
        target = self.dir / "real" / "q.json"
        link = self.dir / "q.json"
        os.symlink(target, link)
        atomic_write_json(link, [1], prefix=".q-")
        self.assertTrue(link.is_symlink())
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), [1])


if __name__ == "__main__":
    unittest.main()
