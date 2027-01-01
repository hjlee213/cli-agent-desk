"""Agent-agnostic value types shared by the data loaders, UI and tests.

Provider modules build these records; the TUI only reads them. Nothing here
knows where a conversation came from.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone

ALL_WORKSPACES = "ALL"
DEFAULT_WINDOW = 1_000_000
_TIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$")


def canonical_path(path: str) -> str:
    """``path`` in one spelling: repeated slashes, ``.`` parts and a trailing slash dropped, ``..`` resolved.

    ``/a//app/`` and ``/a/app`` name one folder. Empty text and the ``ALL_WORKSPACES`` sentinel come back unchanged.
    """
    if not path or path == ALL_WORKSPACES:
        return path
    normal = os.path.normpath(path)
    return "/" + normal.lstrip("/") if normal.startswith("//") else normal  # POSIX keeps exactly two leading slashes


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
    waiting_for: str | None = None  # "input needed" or "permission prompt" while the conversation waits on the user
    is_alive: bool = False  # a live agent process holds the conversation, whatever it is doing
    status_since: datetime | None = None  # when the live run state last changed; None when the provider does not say
    provider: str = ""  # name of the provider that owns the conversation ("claude", "agy"); set by each list_conversations()

    @property
    def is_running(self) -> bool:
        return "RUNNING" in self.status

    @property
    def is_waiting(self) -> bool:
        return "WAITING" in self.status

    @property
    def is_background(self) -> bool:
        """Idle, with a background shell of the agent still running. Not busy and not waiting on the user."""
        return "BACKGROUND" in self.status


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
