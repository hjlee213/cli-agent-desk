"""statusLine hooks that fill the quota cache the Right pane reads.

``bin/statusline-usage claude|agy`` is set as the ``statusLine`` command of Claude Code or the agy CLI.
Both CLIs pipe a JSON payload to it on every status refresh. The hook copies the quota figures into the
provider's ``quota_path`` (``~/.cache/ai-usage/{claude,agy}.json``) and prints the model name as the status line.
Without quota figures (API-key login, or no response yet) it leaves the last cache in place.

``--install-statusline`` only prints the ``settings.json`` entry. The settings screen's "Claude quota hook" and "agy quota hook"
rows add or remove that entry (``toggle_hook``) and change nothing else in the file.
"""

from __future__ import annotations

import json
import shlex
import shutil
import stat
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from ._storage import atomic_write_json
from .providers import get_provider
from .providers.agy import AGY_DATA_DIR
from .providers.claude import claude_root

HOOK_NAME = "statusline-usage"
HOOK_PATH = Path(__file__).resolve().parent.parent / "bin" / HOOK_NAME

_CLAUDE_WINDOWS = ("five_hour", "seven_day")


def _number(value: object) -> float | int | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _model_name(payload: dict) -> str:
    model = payload.get("model")
    if isinstance(model, dict):
        for key in ("display_name", "id"):
            if isinstance(model.get(key), str) and model[key]:
                return model[key]
    return ""


def _claude_cache(payload: dict) -> dict:
    """``five_hour`` / ``seven_day`` windows from ``rate_limits``, in the shape ``claude.load_quota`` reads."""
    limits = payload.get("rate_limits") if isinstance(payload.get("rate_limits"), dict) else {}
    windows = {}
    for key in _CLAUDE_WINDOWS:
        window = limits.get(key) if isinstance(limits.get(key), dict) else {}
        entry = {}
        if _number(window.get("used_percentage")) is not None:
            entry["used_pct"] = window["used_percentage"]
        if _number(window.get("resets_at")) is not None:
            entry["resets_at"] = window["resets_at"]
        if entry:
            windows[key] = entry
    return windows


def _agy_cache(payload: dict) -> dict:
    """The ``quota`` map (``gemini-5h``, ``gemini-weekly``, ...) in the shape ``agy.load_quota`` reads."""
    quota = payload.get("quota") if isinstance(payload.get("quota"), dict) else {}
    kept = {}
    for name, entry in quota.items():
        if isinstance(entry, dict) and _number(entry.get("remaining_fraction")) is not None:
            kept[name] = {key: entry[key] for key in ("remaining_fraction", "reset_time") if key in entry}
    return {"quota": kept} if kept else {}


_BUILDERS: dict[str, Callable[[dict], dict]] = {"claude": _claude_cache, "agy": _agy_cache}


def _read_record(path: Path) -> dict:
    """The cache record as a dict; empty when the file is missing, unreadable or not a JSON object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _merged(name: str, old: dict, figures: dict) -> dict:
    """``old`` with ``figures`` laid over it one window at a time: a window the payload lacks keeps its old figures."""
    record = dict(old)
    if name == "claude":
        record.update(figures)
    else:
        quota = old.get("quota") if isinstance(old.get("quota"), dict) else {}
        record["quota"] = {**quota, **figures["quota"]}
    return record


def run_hook(name: str, stdin: TextIO, stdout: TextIO, now: float | None = None) -> int:
    """Read one statusLine payload from ``stdin``, update the cache and print the status line. Never raises on bad input."""
    try:
        payload = json.load(stdin)
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    model = _model_name(payload)
    stdout.write((model or name) + "\n")
    figures = _BUILDERS[name](payload)
    if figures:
        path = get_provider(name).quota_path
        record = _merged(name, _read_record(path), figures)
        record.update({"updated_at": int(time.time() if now is None else now), "model": model})
        try:
            atomic_write_json(path, record, prefix=f".{name}-")
        except OSError:
            pass  # a read-only cache directory must not break the CLI's status line
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in _BUILDERS:
        print(f"usage: {HOOK_NAME} {'|'.join(_BUILDERS)}", file=sys.stderr)
        return 2
    return run_hook(args[0], sys.stdin, sys.stdout)


# ---- --install-statusline ------------------------------------------------------------------

def settings_path(name: str) -> Path:
    """The CLI's ``settings.json`` that holds its ``statusLine`` entry."""
    return (claude_root() if name == "claude" else AGY_DATA_DIR) / "settings.json"


def hook_command(name: str) -> str:
    return f"python3 {shlex.quote(str(HOOK_PATH))} {name}"


def install_instructions(name: str) -> str:
    """What to add to the CLI's settings, or why nothing needs adding. Reads the settings file and never writes it."""
    path = settings_path(name)
    command = hook_command(name)
    existing = None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            existing = data.get("statusLine")
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        return f"{path} could not be read ({exc}); fix it, then add the entry shown by running this again."
    if isinstance(existing, dict) and HOOK_NAME in str(existing.get("command", "")):
        return f"{path} already runs {HOOK_NAME}; nothing to add."
    snippet = json.dumps({"statusLine": {"type": "command", "command": command}}, indent=2)
    if existing is not None:
        return (
            f"{path} already has a statusLine entry, which is left untouched:\n"
            f"  {json.dumps(existing)}\n"
            f"To feed the quota block, make that command also run:\n  {command}\n"
            f"(it reads the payload from stdin and prints the model name)."
        )
    return f"Add this to {path} (merge it into the existing JSON object), then restart the CLI:\n{snippet}"


# ---- the settings screen's quota hook rows ----------------------------------------------------

def _hook_entry(name: str) -> dict:
    return {"type": "command", "command": hook_command(name)}


def _read_settings(name: str) -> tuple[str, dict, str]:
    """The CLI's settings as ``(state, data, reason)``.

    ``state`` is ``on`` (the statusLine is exactly our entry), ``off`` (no statusLine, or no settings file), ``custom``
    (any other statusLine) or ``unreadable`` (not a JSON object, or not readable). ``data`` is the parsed object, empty
    unless the file was read. ``reason`` is the line the screen shows when a change is refused, else "".
    """
    path = settings_path(name)
    if path.is_symlink() and not path.exists():
        return "unreadable", {}, f"{path} is a broken symlink; left as it is"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "off", {}, ""
    except (OSError, ValueError) as exc:
        return "unreadable", {}, f"{path} could not be read ({exc}); left as it is"
    try:
        data = json.loads(text)
    except ValueError:
        return "unreadable", {}, f"{path} is not valid JSON; left as it is"
    if not isinstance(data, dict):
        return "unreadable", {}, f"{path} is not a JSON object; left as it is"
    entry = data.get("statusLine")
    if entry is None:
        return "off", data, ""
    if entry == _hook_entry(name):
        return "on", data, ""
    command = entry.get("command") if isinstance(entry, dict) else None
    if isinstance(command, str) and HOOK_NAME in command:
        return "custom", data, f"statusLine runs {HOOK_NAME} but not as this checkout's entry; left as it is"
    return "custom", data, "statusLine is set to another command; left as it is"


def hook_state(name: str) -> str:
    """``on``, ``off``, ``custom`` or ``unreadable``: the quota hook row's value (see ``_read_settings``)."""
    return _read_settings(name)[0]


def toggle_hook(name: str) -> str:
    """Turn the quota hook on when it is off, off when it is on, in the CLI's ``settings.json``. Every other key is kept.

    A ``custom`` or ``unreadable`` statusLine is never written. Before a change the file is copied to ``settings.json.bak``
    beside it. A symlink (for example from dotfiles) is written through, so the link stays. The file's permissions are kept.
    Returns the line the settings screen shows.
    """
    state, data, reason = _read_settings(name)
    if state in ("custom", "unreadable"):
        return reason
    if state == "on":
        del data["statusLine"]
    else:
        data["statusLine"] = _hook_entry(name)
    path = settings_path(name)
    target = path.resolve()
    try:
        if target.exists():
            shutil.copy2(target, target.with_name(target.name + ".bak"))
            mode = stat.S_IMODE(target.stat().st_mode)
        else:
            mode = 0o644
        atomic_write_json(target, data, prefix=".settings-", mode=mode)
    except OSError as exc:
        return f"could not save {path}: {exc.strerror or exc}"
    return f"{'on' if state == 'off' else 'off'}; restart {name} to apply"
