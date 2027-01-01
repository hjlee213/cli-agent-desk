"""The settings popup in a real tmux server: ``display-popup`` opens ``desk-cli --settings`` on a private socket, and a key
pressed in it reaches config.json. A pty stands in for the terminal the tmux client is attached to.

Everything runs under a temporary directory (tmux socket, XDG config and cache, fake agent CLIs), so the user's own
config and any running desk are never touched. The command is built with ``env`` so the paths survive the login shell
that tmux starts for popups, which resets XDG variables.
"""

from __future__ import annotations

import fcntl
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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

WRAPPER = Path(__file__).resolve().parent.parent / "bin" / "desk-cli"


def _reap(process: subprocess.Popen) -> None:
    """Stop ``process`` if it still runs, and collect it, so no test leaves a child behind."""
    if process.poll() is None:
        process.kill()
    process.wait()
    for pipe in (process.stdout, process.stderr):
        if pipe is not None:
            pipe.close()


@unittest.skipUnless(shutil.which("tmux") and os.name == "posix", "needs tmux on a POSIX system")
class SettingsPopupTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.config_root = root / "config"
        self.cache_root = root / "cache"
        bindir = root / "bin"
        bindir.mkdir()
        for name in ("claude", "agy"):  # the popup lists installed CLIs only, so fake ones are enough
            script = bindir / name
            script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            script.chmod(0o755)
        tmux_dir = root / "tmux"
        tmux_dir.mkdir()
        home = root / "home"  # the quota rows read the CLIs' settings files under HOME: keep them out of the user's home
        home.mkdir()
        self.env = dict(os.environ, TMUX="", TMUX_TMPDIR=str(tmux_dir), XDG_CONFIG_HOME=str(self.config_root),
                        XDG_CACHE_HOME=str(self.cache_root), PATH=f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
                        HOME=str(home), CLAUDE_CONFIG_DIR=str(home / ".claude"))
        self.env.pop("CLI_AGENT_DESK_CLI_IN_TMUX", None)
        self.socket = f"desk-settings-test-{os.getpid()}"
        self.run_tmux("new-session", "-d", "-s", "desk-cli", "-x", "80", "-y", "24", "sleep 600")
        self.addCleanup(self.run_tmux, "kill-server")
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        self.master = master
        self.addCleanup(os.close, master)
        client = subprocess.Popen(["tmux", "-L", self.socket, "attach-session", "-t", "desk-cli"],
                                  stdin=slave, stdout=slave, stderr=slave, env=self.env, start_new_session=True)
        os.close(slave)
        self.addCleanup(_reap, client)
        for _ in range(50):  # the popup needs an attached client to open on
            if self.run_tmux("list-clients").stdout.strip():
                break
            time.sleep(0.1)

    def run_tmux(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["tmux", "-L", self.socket, *args], env=self.env, capture_output=True, text=True)

    def popup_command(self) -> str:
        """The command the desk runs for its popup, with this test's paths named explicitly."""
        return shlex.join(["env", f"XDG_CONFIG_HOME={self.config_root}", f"XDG_CACHE_HOME={self.cache_root}",
                           f"PATH={self.env['PATH']}", f"HOME={self.env['HOME']}",
                           f"CLAUDE_CONFIG_DIR={self.env['CLAUDE_CONFIG_DIR']}",
                           sys.executable, str(WRAPPER), "--settings"])

    def test_the_popup_opens_and_a_key_in_it_saves_a_value(self) -> None:
        config_dir = self.config_root / "cli-agent-desk" / "desk-cli"
        config_dir.mkdir(parents=True)
        (config_dir / "config.json").write_text(json.dumps({"default_provider": "claude", "other": 1}), encoding="utf-8")
        popup = subprocess.Popen(["tmux", "-L", self.socket, "display-popup", "-E", "-w", "40", "-h", "16", "-T", " Settings ",
                                  self.popup_command()], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(_reap, popup)
        time.sleep(3)  # the settings process starts and switches the terminal to raw mode before it reads keys
        self.assertIsNone(popup.poll(), "the popup stays open while the settings screen runs")
        os.write(self.master, b"j")  # down past Centre margin to Refresh (the refresh interval)
        time.sleep(0.3)
        os.write(self.master, b"j")
        time.sleep(0.5)
        os.write(self.master, b"\r")  # 60 s -> 120 s
        time.sleep(0.8)
        os.write(self.master, b"q")
        _out, err = popup.communicate(timeout=10)
        self.assertEqual(popup.returncode, 0, err)
        saved = json.loads((config_dir / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, {"default_provider": "claude", "other": 1, "interval": 120})  # other keys are kept


if __name__ == "__main__":
    unittest.main()
