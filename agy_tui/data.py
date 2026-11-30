"""Read-only data access for agy conversations, transcripts and quota.

Every loader is defensive: a missing, locked or corrupt file yields an empty
result instead of an exception, so the TUI keeps rendering.
"""

from __future__ import annotations

import collections
import json
import os
import re
import sqlite3
import urllib.parse
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ._storage import cache_dir

AGY_DATA_DIR = Path.home() / ".gemini" / "antigravity-cli"
DB_PATH = AGY_DATA_DIR / "conversation_summaries.db"
BRAIN_DIR = AGY_DATA_DIR / "brain"
AI_USAGE_CACHE = cache_dir() / "ai-usage" / "agy.json"
PROJECT_ROOT = Path.home() / "Project"
TERMUX_PREFIX = Path("/data/data/com.termux/files/usr")

ALL_WORKSPACES = "ALL"
DEFAULT_WINDOW = 1_000_000
# Context-window estimates by model-name prefix; anything else uses DEFAULT_WINDOW.
MODEL_WINDOWS: tuple[tuple[str, int], ...] = (
    ("claude-", 200_000),
    ("gpt-oss-", 128_000),
)

_CONVERSATION_SQL = """
SELECT conversation_id, title, preview, step_count, last_modified_time,
       workspace_uris, status, project_id, parent_conversation_id
FROM conversation_summaries
WHERE killed = 0{children}
ORDER BY last_modified_time DESC
LIMIT ?
"""
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.DOTALL)
_WRAPPER_RE = re.compile(r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?</\1>", re.DOTALL)
_TIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$")


@dataclass(frozen=True)
class ConversationSummary:
    conversation_id: str
    title: str
    preview: str
    step_count: int
    last_modified_time: datetime | None
    workspace_path: str
    project_id: str
    status: str
    parent_conversation_id: str

    @property
    def is_running(self) -> bool:
        return "RUNNING" in self.status


@dataclass(frozen=True)
class TranscriptMessage:
    step_index: int
    role: str  # "user" | "assistant" | "tool"
    text: str
    timestamp: datetime | None
    tool_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class ContextStats:
    conversation_id: str
    model: str = ""
    input_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    context_tokens: int = 0
    estimated_window: int = DEFAULT_WINDOW
    usage_pct: float = 0.0
    turn_count: int = 0
    last_turn_at: datetime | None = None
    has_data: bool = False


@dataclass(frozen=True)
class QuotaInfo:
    model: str | None
    five_hour_remaining_pct: float | None
    weekly_remaining_pct: float | None
    updated_at: datetime | None


def parse_time(value: object) -> datetime | None:
    """Parse ISO-8601 timestamps (including 'Z' and nanosecond fractions) to aware UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    match = _TIME_RE.match(text)
    if match:
        digits = (match.group(3) or "")[:6]
        frac = f".{(digits + '000000')[:6]}" if digits else ""
        text = f"{match.group(1)}T{match.group(2)}{frac}{match.group(4)}"
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def first_line(text: object) -> str:
    if not isinstance(text, str):
        return ""
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def decode_workspace(raw: object) -> str:
    """Return the first workspace in a ``workspace_uris`` JSON array as a plain path."""
    try:
        uris = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ""
    if isinstance(uris, str):
        uris = [uris]
    if not isinstance(uris, list):
        return ""
    for uri in uris:
        if not isinstance(uri, str) or not uri:
            continue
        path = uri[len("file://"):] if uri.startswith("file://") else uri
        return urllib.parse.unquote(path)
    return ""


def existing_dir(path: str) -> str:
    """``path`` when it is an existing directory, otherwise the home directory."""
    return path if path and Path(path).is_dir() else str(Path.home())


def is_termux(env: Mapping[str, str] | None = None, prefix: Path = TERMUX_PREFIX) -> bool:
    """True when running inside Termux (even if TERMUX_VERSION was dropped under X11/tmux)."""
    source = os.environ if env is None else env
    if source.get("TERMUX_VERSION") or source.get("PREFIX") == str(prefix):
        return True
    return prefix.is_dir()


def agy_env(base: Mapping[str, str] | None = None, *, termux: bool | None = None) -> dict[str, str]:
    """Environment for spawning ``agy``: ensure ``TERMUX_VERSION`` only on Termux."""
    env = dict(os.environ if base is None else base)
    if is_termux(env) if termux is None else termux:
        env.setdefault("TERMUX_VERSION", "1")
    return env


def workspace_label(path: str) -> str:
    if path == ALL_WORKSPACES:
        return ALL_WORKSPACES
    if not path:
        return "(unknown)"
    return Path(path).name or path


def _to_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _sqlite_ro_uri(db_path: Path) -> str:
    return f"file:{urllib.parse.quote(str(db_path))}?mode=ro"


def load_conversations(
    db_path: Path = DB_PATH,
    include_children: bool = False,
    limit: int = 200,
) -> list[ConversationSummary]:
    """Return non-killed conversations, newest first, opened read-only."""
    if not Path(db_path).is_file():
        return []
    children = "" if include_children else " AND (parent_conversation_id IS NULL OR parent_conversation_id = '')"
    conn = None
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(Path(db_path)), uri=True, timeout=1.0)
        rows = conn.execute(_CONVERSATION_SQL.format(children=children), (int(limit),)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()

    conversations: list[ConversationSummary] = []
    for row in rows:
        conversation_id = str(row[0] or "")
        if not conversation_id:
            continue
        preview = str(row[2] or "")
        title = first_line(row[1]) or first_line(preview) or conversation_id[:8]
        conversations.append(
            ConversationSummary(
                conversation_id=conversation_id,
                title=title,
                preview=preview,
                step_count=_to_int(row[3]),
                last_modified_time=parse_time(row[4]),
                workspace_path=decode_workspace(row[5]),
                project_id=str(row[7] or ""),
                status=str(row[6] or ""),
                parent_conversation_id=str(row[8] or ""),
            )
        )
    return conversations


def discover_workspaces(
    conversations: list[ConversationSummary],
    project_root: Path = PROJECT_ROOT,
    added: Sequence[str] = (),
    hidden: Collection[str] = (),
) -> list[str]:
    """Return ``ALL`` first, then unique workspaces by recency, then user-added folders, then ~/Project subdirectories.

    Paths in ``hidden`` are left out of every group; ``ALL`` itself is never hidden.
    """
    hidden_set = {path for path in hidden if path and path != ALL_WORKSPACES}
    result = [ALL_WORKSPACES]
    seen = {ALL_WORKSPACES}

    def consider(path: str) -> None:
        if path and path not in seen and path not in hidden_set:
            seen.add(path)
            result.append(path)

    for conv in conversations:
        consider(conv.workspace_path)
    for path in added:
        consider(path)
    try:
        if project_root.is_dir():
            for child in sorted(project_root.iterdir()):
                if child.name.startswith(".") or not child.is_dir():
                    continue
                consider(str(child))
    except OSError:
        pass
    return result


def filter_conversations(
    conversations: list[ConversationSummary],
    workspace: str = ALL_WORKSPACES,
    query: str = "",
) -> list[ConversationSummary]:
    needle = query.strip().casefold()
    matches = []
    for conv in conversations:
        if workspace != ALL_WORKSPACES and conv.workspace_path != workspace:
            continue
        if needle:
            haystack = " ".join((conv.title, conv.preview, conv.workspace_path)).casefold()
            if needle not in haystack:
                continue
        matches.append(conv)
    return matches


def clean_user_text(raw: str) -> str:
    """Strip agy's ``<USER_REQUEST>`` / metadata wrappers from a user prompt."""
    match = _USER_REQUEST_RE.search(raw)
    if match:
        return match.group(1).strip()
    if "<USER_REQUEST>" in raw:
        return raw.split("<USER_REQUEST>", 1)[1].strip()
    return _WRAPPER_RE.sub("", raw).strip()


def estimate_window(model: str) -> int:
    lowered = model.lower()
    for prefix, window in MODEL_WINDOWS:
        if lowered.startswith(prefix):
            return window
    return DEFAULT_WINDOW


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _tool_names(calls: object) -> tuple[str, ...]:
    if not isinstance(calls, list):
        return ()
    return tuple(
        str(call["name"])
        for call in calls
        if isinstance(call, dict) and isinstance(call.get("name"), str) and call["name"]
    )


def load_transcript(
    conv_id: str,
    brain_dir: Path = BRAIN_DIR,
    max_messages: int = 30,
    stats_only: bool = False,
) -> tuple[list[TranscriptMessage], ContextStats]:
    """Return the last ``max_messages`` messages plus context stats for one conversation.

    ``stats_only`` skips building messages (the Right pane only needs the stats), so it
    returns ``[]`` for the messages.
    """
    stats = ContextStats(conversation_id=conv_id)
    if not conv_id or "/" in conv_id or conv_id in (".", ".."):
        return [], stats
    path = Path(brain_dir) / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not path.is_file():
        return [], stats

    messages: collections.deque[TranscriptMessage] = collections.deque(maxlen=max(0, max_messages))
    turns = 0
    model = ""
    latest_tokens: dict | None = None
    last_time: datetime | None = None
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                kind = entry.get("type")
                step = _to_int(entry.get("step_index"), -1)
                stamp = parse_time(entry.get("created_at"))
                if kind == "USER_INPUT":
                    turns += 1
                    text = "" if stats_only else clean_user_text(_text(entry.get("content")))
                    if text:
                        messages.append(TranscriptMessage(step, "user", text, stamp))
                elif kind == "PLANNER_RESPONSE":
                    text = "" if stats_only else _text(entry.get("content")).strip()
                    names = () if stats_only else _tool_names(entry.get("tool_calls"))
                    if text:
                        messages.append(TranscriptMessage(step, "assistant", text, stamp, names))
                    elif names:
                        messages.append(TranscriptMessage(step, "tool", "", stamp, names))
                    if isinstance(entry.get("model"), str) and entry["model"]:
                        model = entry["model"]
                    if any(key in entry for key in ("input_tokens", "cache_read_tokens", "output_tokens")):
                        latest_tokens = entry
                else:
                    continue
                if stamp is not None:
                    last_time = stamp
    except OSError:
        pass

    if latest_tokens is None:
        return list(messages), ContextStats(
            conversation_id=conv_id,
            model=model,
            estimated_window=estimate_window(model),
            turn_count=turns,
            last_turn_at=last_time,
        )

    input_tokens = _to_int(latest_tokens.get("input_tokens"))
    cache_read = _to_int(latest_tokens.get("cache_read_tokens"))
    output_tokens = _to_int(latest_tokens.get("output_tokens"))
    context_tokens = input_tokens + cache_read
    window = estimate_window(model)
    stats = ContextStats(
        conversation_id=conv_id,
        model=model,
        input_tokens=input_tokens,
        cache_read_tokens=cache_read,
        output_tokens=output_tokens,
        context_tokens=context_tokens,
        estimated_window=window,
        usage_pct=min(100.0, context_tokens / window * 100.0),
        turn_count=turns,
        last_turn_at=last_time,
        has_data=True,
    )
    return list(messages), stats


def _remaining_pct(entry: object) -> float | None:
    if not isinstance(entry, dict):
        return None
    fraction = entry.get("remaining_fraction")
    if isinstance(fraction, bool) or not isinstance(fraction, (int, float)):
        return None
    return max(0.0, min(100.0, float(fraction) * 100.0))


def load_quota(cache_path: Path = AI_USAGE_CACHE) -> QuotaInfo | None:
    """Summarise the Gemini quota windows written by the ai-usage statusline hook."""
    try:
        data = json.loads(Path(cache_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    quota = data.get("quota") if isinstance(data.get("quota"), dict) else {}
    five_hour = _remaining_pct(quota.get("gemini-5h"))
    weekly = _remaining_pct(quota.get("gemini-weekly"))
    if five_hour is None and weekly is None:
        return None
    updated_at = None
    stamp = data.get("updated_at")
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        try:
            updated_at = datetime.fromtimestamp(stamp, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            updated_at = None
    model = data.get("model")
    return QuotaInfo(
        model=model if isinstance(model, str) else None,
        five_hour_remaining_pct=five_hour,
        weekly_remaining_pct=weekly,
        updated_at=updated_at,
    )
