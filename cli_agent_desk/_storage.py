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
) -> None:
    """Replace ``path`` with ``payload`` as indented JSON; the temp file is removed on any error.

    ``replace_fn`` is the final rename. Callers that want the rename looked up at call
    time (for example so a test can patch ``os.replace``) pass ``os.replace`` explicitly.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        replace_fn(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
