"""User workspace preferences (``workspaces.json``): folders added by hand and workspaces hidden from the list.

Reads are defensive: a missing, corrupt or wrongly typed file behaves like no
saved preferences. Writes go through a temp file plus ``os.replace`` so a reader
never sees a half-written file. The ``add``/``remove``/``hide``/``unhide``
helpers are pure: they return a new ``WorkspacePrefs`` and never touch disk.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from ._storage import atomic_write_json
from .data import ALL_WORKSPACES, canonical_path
from .providers import Provider, get_provider


def default_workspaces_path(provider: Provider | None = None) -> Path:
    """``workspaces.json`` inside the provider's config directory (agy's by default)."""
    return (get_provider() if provider is None else provider).config_dir / "workspaces.json"


DEFAULT_WORKSPACES_PATH = default_workspaces_path()


@dataclass(frozen=True)
class WorkspacePrefs:
    added: tuple[str, ...] = ()  # folders the user added by path, in the order they were added
    hidden: tuple[str, ...] = ()  # workspaces the user hid from the dropdown and the cycle


def normalize_workspace_path(raw: str) -> str:
    """Absolute form of a typed path: ``~`` expanded, ``..`` and trailing slashes resolved.

    Symlinks are left alone so a path keeps the spelling the conversation database uses.
    """
    text = raw.strip()
    if not text:
        return ""
    return os.path.abspath(os.path.expanduser(text))


def _clean_paths(raw: object) -> tuple[str, ...]:
    """Strings from a JSON list, stripped and de-duplicated; anything else is dropped."""
    if not isinstance(raw, list):
        return ()
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        text = canonical_path(item.strip())  # before the duplicate check: "/a//app/" and "/a/app" are one folder
        if not text or text == ALL_WORKSPACES or text in cleaned:
            continue
        cleaned.append(text)
    return tuple(cleaned)


def read_workspace_prefs(path: Path = DEFAULT_WORKSPACES_PATH) -> WorkspacePrefs:
    """The saved preferences, or ``WorkspacePrefs()`` when the file is missing or unusable."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return WorkspacePrefs()
    if not isinstance(data, dict):
        return WorkspacePrefs()
    return WorkspacePrefs(added=_clean_paths(data.get("added")), hidden=_clean_paths(data.get("hidden")))


def write_workspace_prefs(prefs: WorkspacePrefs, path: Path = DEFAULT_WORKSPACES_PATH) -> None:
    """Atomically replace the preferences file (see ``atomic_write_json``)."""
    # replace_fn=os.replace is looked up here, at call time, so tests can patch it.
    atomic_write_json(
        Path(path),
        {"added": list(prefs.added), "hidden": list(prefs.hidden)},
        prefix=".workspaces-",
        replace_fn=os.replace,
    )


def add_workspace(prefs: WorkspacePrefs, raw_path: str) -> tuple[WorkspacePrefs, str]:
    """Add a folder to ``added`` and unhide it. Returns the new prefs and the normalized path.

    An empty path, or the ``ALL`` sentinel, changes nothing and returns ``""``. The sentinel is
    checked before normalizing too, since a relative ``ALL`` would otherwise become ``<cwd>/ALL``.
    """
    norm = normalize_workspace_path(raw_path)
    if not norm or norm == ALL_WORKSPACES or raw_path.strip() == ALL_WORKSPACES:
        return prefs, ""
    added = prefs.added if norm in prefs.added else (*prefs.added, norm)
    hidden = tuple(path for path in prefs.hidden if path != norm)
    return WorkspacePrefs(added=added, hidden=hidden), norm


def remove_workspace(prefs: WorkspacePrefs, path: str) -> WorkspacePrefs:
    """Forget a user-added folder. ``hidden`` is left as it is."""
    return WorkspacePrefs(added=tuple(item for item in prefs.added if item != path), hidden=prefs.hidden)


def hide_workspace(prefs: WorkspacePrefs, path: str) -> WorkspacePrefs:
    """Hide a workspace from the list; ``ALL`` can never be hidden."""
    if not path or path == ALL_WORKSPACES or path in prefs.hidden:
        return prefs
    return WorkspacePrefs(added=prefs.added, hidden=(*prefs.hidden, path))


def unhide_workspace(prefs: WorkspacePrefs, path: str) -> WorkspacePrefs:
    return WorkspacePrefs(added=prefs.added, hidden=tuple(item for item in prefs.hidden if item != path))


def _split_for_completion(raw: str) -> tuple[str, str]:
    """Split typed text into the directory part (as typed, ``~`` kept) and the name prefix still being typed."""
    if raw.endswith("/"):
        return raw, ""
    parent, prefix = os.path.split(raw)
    return parent, prefix


def complete_directory(raw: str) -> tuple[str, list[str]]:
    """Tab completion for a directory path.

    Returns ``(completed_text, matching_names)``. One match completes to the full
    name with a trailing ``/``; several matches complete to their common prefix.
    Dotfiles are only offered once the typed name starts with ``.``. Empty input
    means the home directory, and a leading ``~`` is kept as typed.
    """
    text = raw or "~/"
    if text == "~":
        text = "~/"
    parent_text, prefix = _split_for_completion(text)
    listing = os.path.expanduser(parent_text) or "."
    try:
        names = sorted(
            entry.name
            for entry in os.scandir(listing)
            if entry.name.startswith(prefix)
            and (not entry.name.startswith(".") or prefix.startswith("."))
            and entry.is_dir()
        )
    except OSError:
        return raw, []
    if not names:
        return raw, []
    if len(names) == 1:
        return os.path.join(parent_text, names[0]) + "/", names
    common = os.path.commonprefix(names)
    return os.path.join(parent_text, common), names
