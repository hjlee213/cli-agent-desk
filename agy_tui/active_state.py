"""Shared "which conversation is in the centre pane" record for the tmux workspace.

The Left pane writes it when the user switches conversations; the Right pane
watches it and locks onto a brand-new conversation when ``conversation_id`` is
still empty. Writes go through a temp file plus ``os.replace`` so a reader never
sees a half-written file.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ._storage import atomic_write_json, cache_dir
from .data import ConversationSummary, parse_time

DEFAULT_STATE_PATH = cache_dir() / "agy-tui" / "active.json"


@dataclass(frozen=True)
class ActiveState:
    conversation_id: str | None = None
    workspace_path: str = ""
    title: str = ""
    launched_at: str = ""
    known_ids: tuple[str, ...] = field(default_factory=tuple)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_active_state(path: Path = DEFAULT_STATE_PATH) -> ActiveState | None:
    """Return the recorded state, or ``None`` when the file is missing or unreadable."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    conv = data.get("conversation_id")
    known = data.get("known_ids")
    return ActiveState(
        conversation_id=conv if isinstance(conv, str) and conv else None,
        workspace_path=data["workspace_path"] if isinstance(data.get("workspace_path"), str) else "",
        title=data["title"] if isinstance(data.get("title"), str) else "",
        launched_at=data["launched_at"] if isinstance(data.get("launched_at"), str) else "",
        known_ids=tuple(item for item in known if isinstance(item, str)) if isinstance(known, list) else (),
    )


def write_active_state(state: ActiveState, path: Path = DEFAULT_STATE_PATH) -> None:
    """Atomically replace the state file (see ``atomic_write_json``)."""
    payload = asdict(state)
    payload["known_ids"] = list(state.known_ids)
    atomic_write_json(Path(path), payload, prefix=".active-", replace_fn=os.replace)


def resolve_new_conversation(
    conversations: list[ConversationSummary],
    state: ActiveState,
) -> ConversationSummary | None:
    """Pick the conversation a fresh ``agy`` session created after ``launched_at``.

    Candidates are conversations not in ``known_ids`` and touched at or after
    ``launched_at``. Ranking prefers the launched workspace, then RUNNING status,
    then the newest activity.
    """
    launched = parse_time(state.launched_at)
    known = set(state.known_ids)
    candidates = []
    for conv in conversations:
        if conv.conversation_id in known or conv.parent_conversation_id:
            continue
        if launched is not None and (conv.last_modified_time is None or conv.last_modified_time < launched):
            continue
        candidates.append(conv)
    if not candidates:
        return None

    def rank(conv: ConversationSummary) -> tuple[bool, bool, datetime]:
        same_workspace = bool(state.workspace_path) and conv.workspace_path == state.workspace_path
        newest = conv.last_modified_time or datetime.min.replace(tzinfo=timezone.utc)
        return (same_workspace, conv.is_running, newest)

    return max(candidates, key=rank)
