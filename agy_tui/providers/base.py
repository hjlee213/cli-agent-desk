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
