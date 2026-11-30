"""Agent-agnostic value types shared by the data loaders, UI and tests.

Provider modules build these records; the TUI only reads them. Nothing here
knows where a conversation came from.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

ALL_WORKSPACES = "ALL"
DEFAULT_WINDOW = 1_000_000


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
