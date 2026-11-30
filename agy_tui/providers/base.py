"""Shared shape of a provider: the tmux identifiers and UI labels one agent's workspace uses.

Two workspaces (one per agent) can run side by side only if every tmux name differs,
so each provider supplies its own ``TmuxNames``.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TmuxNames:
    socket: str  # private tmux server (``tmux -L <socket>``)
    session: str  # workspace session on that server
    in_tmux_env: str  # env var marking panes the launcher started
    new_title: str  # window title for a brand-new conversation
    composer_buffer: str  # dedicated paste buffer for the composer
    option_prefix: str  # session/pane options are named ``@<prefix>_<name>``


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
