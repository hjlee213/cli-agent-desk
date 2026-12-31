"""Shared shape of a provider: the tmux identifiers and UI labels one agent's workspace uses.

Two workspaces (one per agent) can run side by side only if every tmux name differs,
so each provider supplies its own ``TmuxNames``.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from ..models import ConversationSummary, ContextStats, QuotaInfo, TranscriptMessage

RUN_BUSY, RUN_IDLE, RUN_WAITING = "busy", "idle", "waiting"  # ``LiveSession.status`` values
RUN_BACKGROUND = "background"  # idle, but a background shell of the agent is still running (Claude Code writes "shell")


@dataclass(frozen=True)
class LiveSession:
    """Run state of a conversation whose agent process is alive (``Provider.live_states``)."""

    status: str  # RUN_BUSY, RUN_IDLE, RUN_WAITING or RUN_BACKGROUND
    waiting_for: str | None = None  # "input needed" or "permission prompt" while waiting
    status_since: float | None = None  # epoch seconds the status began; None when the provider does not say
    pid: int | None = None  # the agent process, whose children are checked before a reclaim; None when unknown


@dataclass(frozen=True)
class TmuxNames:
    socket: str  # private tmux server (``tmux -L <socket>``)
    session: str  # workspace session on that server
    in_tmux_env: str  # env var marking panes the launcher started
    new_title: str  # window title for a brand-new conversation
    option_prefix: str  # session/pane options are named ``@<prefix>_<name>``
    bin_name: str  # launcher program name the user sees and types (``desk-agy``); pane commands re-run ``bin/<bin_name>``

    def opt(self, name: str) -> str:
        """Full name of a user option on this workspace's session or panes: ``@<option_prefix>_<name>``."""
        return f"@{self.option_prefix}_{name}"


@dataclass(frozen=True)
class UiLabels:
    provider: str  # display name of the agent, used in the sentences below
    quota_title: str  # heading of the quota block in the Right pane
    run_status: str  # label before RUNNING / IDLE
    cache_read: str  # label of the cache-read token row
    accent_sgr: str = "36"  # SGR code(s) for the chrome accent, e.g. "38;5;173"
    accent_tmux: str = "cyan"  # tmux colour name for the active pane border, e.g. "colour173"
    brand_name: str = ""  # caption under the Right pane mascot, e.g. "claude"
    brand_art: tuple[tuple[str, ...], ...] = ()  # 3x3 mascot: SGR code per filled 2-column block, "" for an empty cell
    glyph: str = ""  # one character marking the provider in the merged conversation list, e.g. "✻"
    glyph_sgr: str = ""  # SGR code of ``glyph``, e.g. "38;5;173"

    @property
    def new_session_title(self) -> str:
        return f"New {self.provider} session"

    @property
    def new_session_hint(self) -> str:
        return f"Press Enter to start new {self.provider} session here, or o to open in new window."


# The TUI reaches every provider through this shape. ``running_ids`` and ``transcript_stamp`` are not called by the app yet.
# ``Conversation`` is the existing record under the survey's name. It differs from the proposed dataclass: it has
# ``project_id`` and ``status`` and derives ``running`` from ``status`` (``is_running``), instead of storing a ``running`` field.
Conversation = ConversationSummary


@runtime_checkable
class Provider(Protocol):
    name: str
    command: str  # executable that runs the agent CLI, e.g. ``agy``
    bin_name: str  # launcher program name shown to the user, e.g. ``desk-agy``
    tmux: TmuxNames
    state_dir: Path
    config_dir: Path
    quota_path: Path
    needs_discovery: bool  # agy True (its id appears after launch); claude False (--session-id)
    reports_status_since: bool  # True when live_states gives status_since; False turns the idle TTL off
    labels: UiLabels
    window_title: str  # GTK host window title
    wm_class: str  # GTK host WM_CLASS
    icon_name: str  # GTK host icon name

    def list_conversations(self, limit: int = 200) -> list[Conversation]: ...
    def running_ids(self) -> set[str]: ...
    def live_states(self) -> dict[str, LiveSession]: ...  # conversation id -> run state, for live processes only
    def live_stamp(self) -> object | None:
        """Cheap value that moves when a live run state may have changed; None when there is no such signal."""
        return None
    def load_transcript(self, conv_id: str, *, stats_only: bool = False,
                        max_messages: int | None = 30) -> tuple[list[TranscriptMessage], ContextStats]: ...  # None: every message
    def transcript_path(self, conv_id: str) -> Path | None: ...  # the transcript file searched for text; None when there is none
    def transcript_stamp(self, conv_id: str) -> tuple[int, int] | None: ...
    def load_quota(self) -> QuotaInfo | None: ...
    def new_argv(self, session_id: str | None) -> list[str]: ...  # full argv (starts with ``command``) for a new session
    def resume_argv(self, conv_id: str) -> list[str]: ...  # full argv (starts with ``command``) to resume a conversation
    def child_env(self, base: Mapping[str, str] | None = None) -> dict[str, str]: ...
    def clean_user_text(self, raw: str) -> str: ...


def new_session_id(provider: Provider) -> str | None:
    """Id a fresh session starts with, or None when the provider reveals its id only after launch.

    ``needs_discovery`` providers (agy) get None and the Right pane finds the conversation afterwards.
    The others (claude ``--session-id``) get a uuid now, so the new conversation is the active one at once.
    """
    return None if provider.needs_discovery else str(uuid.uuid4())
