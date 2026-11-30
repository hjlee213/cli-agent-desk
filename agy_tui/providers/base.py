"""Shared shape of a provider: the tmux identifiers and UI labels one agent's workspace uses.

Two workspaces (one per agent) can run side by side only if every tmux name differs,
so each provider supplies its own ``TmuxNames``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from ..models import ConversationSummary, ContextStats, QuotaInfo, TranscriptMessage


@dataclass(frozen=True)
class TmuxNames:
    socket: str  # private tmux server (``tmux -L <socket>``)
    session: str  # workspace session on that server
    in_tmux_env: str  # env var marking panes the launcher started
    new_title: str  # window title for a brand-new conversation
    composer_buffer: str  # dedicated paste buffer for the composer
    option_prefix: str  # session/pane options are named ``@<prefix>_<name>``

    def opt(self, name: str) -> str:
        """Full name of a user option on this workspace's session or panes: ``@<option_prefix>_<name>``."""
        return f"@{self.option_prefix}_{name}"


@dataclass(frozen=True)
class UiLabels:
    provider: str  # display name of the agent, used in the sentences below
    quota_title: str  # heading of the quota block in the Right pane
    run_status: str  # label before RUNNING / IDLE
    cache_read: str  # label of the cache-read token row
    switch_hint: str  # composer hint for the key that moves focus to the centre pane

    @property
    def new_session_title(self) -> str:
        return f"New {self.provider} session"

    @property
    def new_session_hint(self) -> str:
        return f"Press Enter to start new {self.provider} session here, or o to open in new window."


# Not wired yet: the TUI still calls the agy functions directly. Introduced so each provider can be checked against one shape.
# ``Conversation`` is the existing record under the survey's name. It differs from the proposed dataclass: it has
# ``project_id`` and ``status`` and derives ``running`` from ``status`` (``is_running``), instead of storing a ``running`` field.
Conversation = ConversationSummary


@runtime_checkable
class Provider(Protocol):
    name: str
    command: str  # executable that runs the agent CLI, e.g. ``agy``
    tmux: TmuxNames
    state_dir: Path
    config_dir: Path
    quota_path: Path
    needs_discovery: bool  # agy True (its id appears after launch); claude False (--session-id)
    labels: UiLabels
    window_title: str  # GTK host window title
    wm_class: str  # GTK host WM_CLASS
    icon_name: str  # GTK host icon name

    def list_conversations(self, limit: int = 200) -> list[Conversation]: ...
    def running_ids(self) -> set[str]: ...
    def load_transcript(self, conv_id: str, *, stats_only: bool = False) -> tuple[list[TranscriptMessage], ContextStats]: ...
    def transcript_stamp(self, conv_id: str) -> tuple[int, int] | None: ...
    def load_quota(self) -> QuotaInfo | None: ...
    def new_argv(self, session_id: str | None) -> list[str]: ...  # full argv (starts with ``command``) for a new session
    def resume_argv(self, conv_id: str) -> list[str]: ...  # full argv (starts with ``command``) to resume a conversation
    def child_env(self, base: Mapping[str, str] | None = None) -> dict[str, str]: ...
    def clean_user_text(self, raw: str) -> str: ...
