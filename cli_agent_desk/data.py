"""Agent-agnostic helpers: workspace discovery, conversation filtering and terminal detection.

The agy loaders (SQLite listing, transcript parsing, quota, launch environment) live in
``providers/agy.py``. They and the shared records are re-exported here so existing
``cli_agent_desk.data`` imports keep working.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path

from .models import (  # noqa: F401  (re-exported)
    ALL_WORKSPACES,
    DEFAULT_WINDOW,
    ContextStats,
    ConversationSummary,
    QuotaInfo,
    TranscriptMessage,
    canonical_path,
    parse_time,
)
from .providers.agy import (  # noqa: F401  (re-exported)
    AGY_DATA_DIR,
    AI_USAGE_CACHE,
    BRAIN_DIR,
    DB_PATH,
    agy_env,
    clean_user_text,
    decode_workspace,
    estimate_window,
    first_line,
    load_conversations,
    load_quota,
    load_transcript,
)

PROJECT_ROOT = Path.home() / "Project"
TERMUX_PREFIX = Path("/data/data/com.termux/files/usr")


def existing_dir(path: str) -> str:
    """``path`` when it is an existing directory, otherwise the home directory."""
    return path if path and Path(path).is_dir() else str(Path.home())


def is_termux(env: Mapping[str, str] | None = None, prefix: Path = TERMUX_PREFIX) -> bool:
    """True when running inside Termux (even if TERMUX_VERSION was dropped under X11/tmux)."""
    source = os.environ if env is None else env
    if source.get("TERMUX_VERSION") or source.get("PREFIX") == str(prefix):
        return True
    return prefix.is_dir()


def workspace_label(path: str) -> str:
    if path == ALL_WORKSPACES:
        return ALL_WORKSPACES
    if not path:
        return "(unknown)"
    return Path(path).name or path


def _parent_tail(path: str, depth: int) -> str:
    """The last ``depth`` parent folders of ``path`` joined by ``/``; the root when there are none."""
    anchor = Path(path).anchor
    parents = [part for part in Path(path).parent.parts if part != anchor]
    return "/".join(parents[-depth:]) or anchor


def workspace_labels(paths: Iterable[str]) -> dict[str, str]:
    """Label of each workspace path: its folder name. Paths that share a name get their parent folders added
    (``app (work)``), as many as it takes for the labels to differ (``app (a/work)``). When even the full path
    does not tell two of them apart, each is labelled by its full path."""
    groups: dict[str, list[str]] = {}
    for path in set(paths):
        if path and path != ALL_WORKSPACES:
            groups.setdefault(Path(path).name or path, []).append(path)
    labels: dict[str, str] = {}
    for name, group in groups.items():
        depth = 0  # parent folders added to the name
        deepest = max(len(Path(path).parent.parts) for path in group)
        tails = {path: name for path in group}
        while len(set(tails.values())) < len(group):
            depth += 1
            if depth > deepest:  # every parent folder is already in the label: the full path is the label
                tails = {path: path for path in group}
                break
            tails = {path: f"{name} ({_parent_tail(path, depth)})" for path in group}
        labels.update(tails)
    return labels


WORKSPACE_SORTS = ("recent", "name", "created")  # the selector's order, see ``discover_workspaces``


def discover_workspaces(
    conversations: list[ConversationSummary],
    project_root: Path = PROJECT_ROOT,
    added: Sequence[str] = (),
    hidden: Collection[str] = (),
    order: str = "recent",
) -> list[str]:
    """Return ``ALL`` first, then unique workspaces by recency, then user-added folders, then ~/Project subdirectories.

    Paths in ``hidden`` are left out of every group; ``ALL`` itself is never hidden. ``order`` (WORKSPACE_SORTS) re-sorts
    the folders after ``ALL``: "name" by shown name, "created" by the earliest known conversation, newest first.
    Every path is put in ``canonical_path`` form before it is listed, so two spellings of one folder give one entry.
    """
    added = [canonical_path(path) for path in added]
    hidden = [canonical_path(path) for path in hidden]
    hidden_set = {path for path in hidden if path and path != ALL_WORKSPACES}
    result = [ALL_WORKSPACES]
    seen = {ALL_WORKSPACES}

    def consider(raw: str) -> None:
        path = canonical_path(raw)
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
    return _sort_workspaces(result, conversations, added, hidden, order)


def _sort_workspaces(listed: list[str], conversations: list[ConversationSummary], added: Sequence[str],
                     hidden: Collection[str], order: str) -> list[str]:
    """``listed`` (ALL first) in ``order``. "recent", and any unknown order, keep the list as it is.

    "created" has no creation time to go on, so a folder's time is its earliest conversation's last activity. Folders
    with no conversation come last: user-added ones newest first, then the rest as listed.
    """
    paths = listed[1:]
    if order == "name":
        labels = workspace_labels([*paths, *hidden])
        paths.sort(key=lambda path: (labels[path].casefold(), path))
    elif order == "created":
        earliest: dict[str, datetime] = {}
        for conv in conversations:
            when, key = conv.last_modified_time, canonical_path(conv.workspace_path)
            if when is not None and (key not in earliest or when < earliest[key]):
                earliest[key] = when
        dated = sorted((path for path in paths if path in earliest), key=lambda path: earliest[path], reverse=True)
        undated = [path for path in paths if path not in earliest]
        added_set = set(added)
        newest_added = [path for path in dict.fromkeys(reversed(added)) if path in undated]
        rest = [path for path in undated if path not in added_set]
        paths = dated + newest_added + rest
    return listed[:1] + paths


_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def merge_conversations(groups: Iterable[Iterable[ConversationSummary]]) -> list[ConversationSummary]:
    """Records of every group in one list, newest activity first. A record with no time sorts last; ties keep group order."""
    merged = [conv for group in groups for conv in group]
    merged.sort(key=lambda conv: conv.last_modified_time or _EPOCH, reverse=True)
    return merged


def filter_conversations(
    conversations: list[ConversationSummary],
    workspace: str = ALL_WORKSPACES,
    query: str = "",
    providers: Collection[str] = (),
    body_matches: Collection[tuple[str, str]] = (),
) -> list[ConversationSummary]:
    """Conversations in ``workspace`` (ALL for every one) whose text holds ``query``, of one of ``providers`` (() for all).

    ``body_matches`` holds (provider, id) pairs whose messages matched a body search; they count even when the title,
    preview and folder do not.
    """
    needle = query.strip().casefold()
    matches = []
    for conv in conversations:
        if providers and conv.provider and conv.provider not in providers:
            continue
        if workspace != ALL_WORKSPACES and conv.workspace_path != workspace:
            continue
        if needle:
            haystack = " ".join((conv.title, conv.preview, conv.workspace_path)).casefold()
            if needle not in haystack and (conv.provider, conv.conversation_id) not in body_matches:
                continue
        matches.append(conv)
    return matches
