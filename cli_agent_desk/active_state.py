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

from ._storage import atomic_write_json
from .providers import Provider, get_provider
from .providers.agy import resolve_new_conversation  # noqa: F401  (agy discovery, re-exported)


def default_state_path(provider: Provider | None = None) -> Path:
    """``active.json`` inside the provider's state directory (agy's by default)."""
    return (get_provider() if provider is None else provider).state_dir / "active.json"


DEFAULT_STATE_PATH = default_state_path()


@dataclass(frozen=True)
class ActiveState:
    conversation_id: str | None = None
    workspace_path: str = ""
    title: str = ""
    launched_at: str = ""
    known_ids: tuple[str, ...] = field(default_factory=tuple)
    provider: str | None = None  # provider of ``conversation_id``; desk-cli always writes it, older files may omit it
    query: str = ""  # body-search query the viewer shows the matching part for; "" (and absent from the file) for none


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
    prov = data.get("provider")
    return ActiveState(
        conversation_id=conv if isinstance(conv, str) and conv else None,
        workspace_path=data["workspace_path"] if isinstance(data.get("workspace_path"), str) else "",
        title=data["title"] if isinstance(data.get("title"), str) else "",
        launched_at=data["launched_at"] if isinstance(data.get("launched_at"), str) else "",
        known_ids=tuple(item for item in known if isinstance(item, str)) if isinstance(known, list) else (),
        provider=prov if isinstance(prov, str) and prov else None,
        query=data["query"] if isinstance(data.get("query"), str) else "",
    )


def write_active_state(state: ActiveState, path: Path = DEFAULT_STATE_PATH) -> None:
    """Atomically replace the state file (see ``atomic_write_json``)."""
    payload = asdict(state)
    payload["known_ids"] = list(state.known_ids)
    if state.provider is None:
        del payload["provider"]  # a record made without a provider stays in the old format
    if not state.query:
        del payload["query"]  # a file without a search reads and looks exactly as before
    atomic_write_json(Path(path), payload, prefix=".active-", replace_fn=os.replace)
