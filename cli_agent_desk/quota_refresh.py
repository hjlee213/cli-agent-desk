"""On-demand quota refresh: ask the CLI for its current quota and rewrite the ai-usage cache.

Nothing here runs on a timer. The desk starts a refresh when the user presses ``r`` (or clicks the refresh row), and
each provider is asked in its own background thread, so the UI keeps drawing. The passive path is unchanged: a CLI
session's statusLine hook keeps the cache up to date while it runs, and the desk re-reads the cache on its own.

Both CLIs answer without a model turn and without saving a conversation:

- ``agy usage --json``: ``command.data.groups[].buckets[]`` with ``id``, ``remaining_fraction`` and ``reset_time``.
  The ids (``gemini-5h``, ``gemini-weekly``, ``3p-5h``, ``3p-weekly``) are the keys the hook writes under ``quota``.
- ``claude -p /usage --output-format json --no-session-persistence``: the ``/usage`` command run non-interactively
  (``num_turns`` 0, ``local_command``). Its ``result`` text has one line per window, for example
  ``Current session: 46% used · ... · resets Jan 1, 4:50am (UTC)`` and ``Current week (all models): 52% used · ...``.
  That is text, so a reply that does not show the lines fails the refresh and the cache keeps its last values.

A provider is called for real at most once per ``MIN_INTERVAL`` seconds. The time of the last call is kept in a stamp
file in the provider's state directory, so every pane and desk sees it. The stamp is written when a call starts, so a
failed call waits too. A result never overwrites a cache record that the hook wrote after the call started.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ._storage import atomic_write_json

MIN_INTERVAL = 30.0  # seconds between real calls to one provider, shared by every pane and desk
CALL_TIMEOUT = 60.0  # seconds one call may run before it counts as failed
SOURCE = "usage"  # ``source`` of a record written here; the statusLine hook writes "statusline"
STAMP_NAME = "quota-refresh.json"

OK, FAILED, THROTTLED = "ok", "failed", "throttled"

Runner = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class Outcome:
    name: str  # provider name, "claude" or "agy"
    status: str  # OK, FAILED or THROTTLED
    wait: float = 0.0  # THROTTLED: seconds until the next real call is allowed


# ---- parsing -------------------------------------------------------------------------------

def _json_object(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


_SESSION = re.compile(r"Current session:\s*(\d+(?:\.\d+)?)% used")
_WEEK = re.compile(r"Current week \(all models\):\s*(\d+(?:\.\d+)?)% used")
_RESET = re.compile(r"resets\s+([A-Za-z]{3})\s+(\d{1,2}),\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*\(([^)]+)\)", re.IGNORECASE)
_MONTHS = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_WINDOWS = (("five_hour", _SESSION), ("seven_day", _WEEK))


def _zone(label: str) -> tzinfo | None:
    if label.upper() in ("UTC", "GMT"):
        return timezone.utc
    try:
        return ZoneInfo(label)
    except (ValueError, OSError, KeyError):  # unknown name, or no tz database on this system
        return None


def _reset_epoch(line: str, now: float) -> int | None:
    """Epoch seconds of the ``resets <Mon D, h:mmam (ZONE)>`` part of a line. The year is the one nearest to ``now``."""
    match = _RESET.search(line)
    if match is None:
        return None
    month = _MONTHS.get(match.group(1).lower())
    zone = _zone(match.group(6))
    if month is None or zone is None:
        return None
    hour = int(match.group(3)) % 12 + (12 if match.group(5).lower() == "pm" else 0)
    minute = int(match.group(4) or 0)
    current = datetime.fromtimestamp(now, tz=timezone.utc).year
    best: float | None = None
    for year in (current - 1, current, current + 1):
        try:
            epoch = datetime(year, month, int(match.group(2)), hour, minute, tzinfo=zone).timestamp()
        except ValueError:
            continue
        if best is None or abs(epoch - now) < abs(best - now):
            best = epoch
    return None if best is None else int(best)


def _tidy(value: float) -> float | int:
    return int(value) if value.is_integer() else value


def parse_claude(stdout: str, now: float) -> dict[str, dict[str, Any]] | None:
    """Window entries (``used_pct``, ``resets_at``) from a ``claude -p /usage`` reply; None when it shows none."""
    data = _json_object(stdout)
    if data is None or data.get("is_error") or data.get("subtype") != "success":
        return None
    text = data.get("result")
    if not isinstance(text, str) or "last-known" in text:  # a snapshot from earlier, not the current figures
        return None
    figures: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        for key, pattern in _WINDOWS:
            match = pattern.search(line)
            if match is not None and key not in figures:
                figures[key] = {"used_pct": _tidy(float(match.group(1))), "resets_at": _reset_epoch(line, now)}
    return figures or None


def parse_agy(stdout: str, now: float) -> dict[str, dict[str, Any]] | None:
    """Quota entries (``remaining_fraction``, ``reset_time``) from ``agy usage --json``; None when it shows none."""
    data = _json_object(stdout)
    if data is None or data.get("status", "SUCCESS") != "SUCCESS":
        return None
    command = data.get("command")
    body = command.get("data") if isinstance(command, dict) else None
    groups = body.get("groups") if isinstance(body, dict) else None
    figures: dict[str, dict[str, Any]] = {}
    for group in groups if isinstance(groups, list) else []:
        buckets = group.get("buckets") if isinstance(group, dict) else None
        for bucket in buckets if isinstance(buckets, list) else []:
            if not isinstance(bucket, dict):
                continue
            ident, fraction = bucket.get("id"), _number(bucket.get("remaining_fraction"))
            if not isinstance(ident, str) or fraction is None:
                continue
            entry: dict[str, Any] = {"remaining_fraction": fraction}
            if isinstance(bucket.get("reset_time"), str):
                entry["reset_time"] = bucket["reset_time"]
            figures[ident] = entry
    return figures or None


_PARSERS: dict[str, Callable[[str, float], dict[str, dict[str, Any]] | None]] = {"claude": parse_claude, "agy": parse_agy}


def argv_for(name: str, command: str) -> list[str]:
    if name == "claude":  # --max-budget-usd only guards against a model turn, which /usage does not make
        return [command, "-p", "/usage", "--output-format", "json", "--no-session-persistence", "--max-budget-usd", "0.05"]
    return [command, "usage", "--json"]


# ---- cache ---------------------------------------------------------------------------------

def _read_record(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(name: str, path: Path, figures: dict[str, dict[str, Any]], now: float, started: float) -> bool:
    """Merge ``figures`` into the cache record. False, and nothing written, when the hook wrote a newer record meanwhile.

    The record keeps what this refresh does not return (``plan_tier``, ``email``, ``model``, and the windows not
    re-read), in the schema the statusLine hook writes.
    """
    old = _read_record(path)
    stamp = _number(old.get("updated_at"))
    if stamp is not None and stamp > started:
        return False
    record = dict(old)
    record.update({"provider": name, "source": SOURCE, "updated_at": int(now)})
    if name == "claude":
        raw = old.get("raw_rate_limits") if isinstance(old.get("raw_rate_limits"), dict) else {}
        record.update(figures)
        record["raw_rate_limits"] = {
            **raw,
            **{key: {"used_percentage": entry["used_pct"], "resets_at": entry["resets_at"]} for key, entry in figures.items()},
        }
    else:
        quota = old.get("quota") if isinstance(old.get("quota"), dict) else {}
        record["quota"] = {**quota, **figures}
    atomic_write_json(path, record, prefix=f".{name}-")
    return True


# ---- throttle ------------------------------------------------------------------------------

def _stamp_path(provider: Any) -> Path:
    return Path(provider.state_dir) / STAMP_NAME


def wait_seconds(provider: Any, now: float, min_interval: float = MIN_INTERVAL) -> float:
    """Seconds until a real call to ``provider`` is allowed; 0 when it may run now."""
    try:
        last = float(json.loads(_stamp_path(provider).read_text(encoding="utf-8"))["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0
    elapsed = now - last
    if not 0 <= elapsed < min_interval:  # never written, or the clock moved back: do not hold the refresh
        return 0.0
    return min_interval - elapsed


def plan(providers: Iterable[Any], now: float, min_interval: float = MIN_INTERVAL) -> tuple[list[Any], list[Outcome]]:
    """Split ``providers`` into those to call now, whose stamp is written here, and THROTTLED outcomes for the rest."""
    due: list[Any] = []
    waiting: list[Outcome] = []
    for provider in providers:
        wait = wait_seconds(provider, now, min_interval)
        if wait > 0:
            waiting.append(Outcome(provider.name, THROTTLED, wait))
            continue
        try:
            atomic_write_json(_stamp_path(provider), {"at": now}, prefix=".quota-refresh-")
        except OSError:
            pass  # an unwritable state directory only loses the throttle
        due.append(provider)
    return due, waiting


# ---- the call ------------------------------------------------------------------------------

def refresh(provider: Any, *, run: Runner = subprocess.run, now: Callable[[], float] = time.time) -> Outcome:
    """Ask ``provider``'s CLI for its quota and rewrite its cache. Never raises; the caller has already claimed the slot."""
    name = provider.name
    started = now()
    parse = _PARSERS.get(name)
    if parse is None:
        return Outcome(name, FAILED)
    try:
        done = run(
            argv_for(name, provider.command),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=CALL_TIMEOUT,
            env=provider.child_env(),
            cwd=str(Path.home()),
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):  # missing CLI, timeout, undecodable output
        return Outcome(name, FAILED)
    if done.returncode != 0:
        return Outcome(name, FAILED)
    figures = parse(done.stdout or "", started)
    if not figures:
        return Outcome(name, FAILED)
    try:
        _write(name, Path(provider.quota_path), figures, now(), started)
    except OSError:
        return Outcome(name, FAILED)
    return Outcome(name, OK)


class Job:
    """One refresh: a thread per provider. ``done`` turns True once every thread has finished; ``outcomes()`` then lists them."""

    def __init__(
        self,
        providers: Sequence[Any],
        *,
        on_done: Callable[[], None] | None = None,
        run: Runner = subprocess.run,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._providers = list(providers)
        self._on_done = on_done
        self._run = run
        self._now = now
        self._lock = threading.Lock()
        self._results: list[Outcome] = []
        self._left = len(self._providers)
        self.done = self._left == 0

    def start(self) -> None:
        for provider in self._providers:
            threading.Thread(target=self._work, args=(provider,), name=f"quota-{provider.name}", daemon=True).start()

    def outcomes(self) -> list[Outcome]:
        with self._lock:
            return list(self._results)

    def _work(self, provider: Any) -> None:
        try:
            outcome = refresh(provider, run=self._run, now=self._now)
        except Exception:  # a bug must not leave the job unfinished: the provider counts as failed
            outcome = Outcome(provider.name, FAILED)
        with self._lock:
            self._results.append(outcome)
            self._left -= 1
            self.done = self._left == 0
            finished = self.done
        if finished and self._on_done is not None:
            self._on_done()


def notice_for(outcomes: Iterable[Outcome]) -> str:
    """The short notice (one line, fits the bottom strip) that says how a refresh went."""
    items = list(outcomes)
    failed = [item.name for item in items if item.status == FAILED]
    if failed:
        return f"quota refresh failed: {', '.join(failed)}"
    if any(item.status == OK for item in items):
        return "quota refreshed"
    wait = max((item.wait for item in items), default=0.0)
    return f"quota: try again in {math.ceil(wait)} s"
