"""Shared helpers for the small JSON files kept under ``~/.cache/cli-agent-desk/<provider>``.

``atomic_write_json`` writes to a temp file in the target's directory and then
replaces the target, so a reader never sees a half-written file.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path


APP_DIR = "cli-agent-desk"  # each provider keeps its files in ``<cache or config dir>/cli-agent-desk/<provider>``


def cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def atomic_write_json(
    path: Path,
    payload: object,
    prefix: str,
    replace_fn: Callable[[str, str | Path], None] = os.replace,
    mode: int | None = None,
) -> None:
    """Replace ``path`` with ``payload`` as indented JSON; the temp file is removed on any error.

    A symlink (for example from dotfiles) is written through: its target file is replaced and the link is kept.
    ``replace_fn`` is the final rename. Callers that want the rename looked up at call
    time (for example so a test can patch ``os.replace``) pass ``os.replace`` explicitly.
    ``mode``, when given, is the permission bits of the new file (a temp file starts as 0600).
    """
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        if mode is not None:
            os.chmod(tmp_name, mode)
        replace_fn(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
