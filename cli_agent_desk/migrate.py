"""One-time move of a provider's files out of the directories used before the rename to cli-agent-desk.

Before the rename each provider kept its files in ``~/.cache/<old>`` and ``~/.config/<old>``
(``claude-tui``, ``agy-tui``). ``migrate_legacy_state`` moves them to the provider's
``state_dir`` and ``config_dir`` and turns the old path into a symlink to the new one. The rest
of the code only knows the new paths, and a process still running the old code (a tmux server
started before the rename) keeps using the same files through the link.

Every step keeps the old data until a verified copy is in place: copy old to ``<new>.migrating``,
compare, rename it to ``new``, park old as ``<old>.migrated``, link old to new, remove the parked
copy. A run that stops part way leaves either the untouched old directory or a complete new one,
and the next run finishes the job. When the old and the new path both hold different data nothing
is touched: there is no merge rule, so the user decides.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from ._storage import cache_dir, config_dir
from .providers.base import Provider

# Provider name -> the directory name it used under ~/.cache and ~/.config before the rename.
LEGACY_NAMES = {"claude": "claude-tui", "agy": "agy-tui"}

ABSENT = "absent"  # no old directory: nothing to move
LINKED = "linked"  # the old path already links to the new one
MOVED = "moved"  # moved by this call
CONFLICT = "conflict"  # old and new both hold different data; left alone
FOREIGN = "foreign"  # the old path is a file or links somewhere else; left alone


def legacy_pairs(provider: Provider) -> list[tuple[Path, Path]]:
    """``(old, new)`` directory pairs for ``provider``: its cache (state) and config directories."""
    old_name = LEGACY_NAMES.get(provider.name)
    if old_name is None:
        return []
    return [(cache_dir() / old_name, Path(provider.state_dir)), (config_dir() / old_name, Path(provider.config_dir))]


def migrate_legacy_state(provider: Provider) -> list[tuple[Path, Path, str]]:
    """Move each of ``provider``'s old directories to its new path; returns ``(old, new, outcome)`` per pair."""
    return [(old, new, migrate_dir(old, new)) for old, new in legacy_pairs(provider)]


def migrate_dir(old: Path, new: Path) -> str:
    """Move ``old`` to ``new`` and leave ``old`` as a symlink to ``new``. Safe to call again at any point."""
    parked = old.with_name(old.name + ".migrated")
    if old.is_symlink():
        return LINKED if old.resolve() == new.resolve() else FOREIGN
    if not old.exists():
        if parked.is_dir() and new.is_dir() and not new.is_symlink():
            _link_and_drop(old, new, parked)  # an earlier run stopped after parking the old directory
            return MOVED
        return ABSENT
    if not old.is_dir():
        return FOREIGN
    if new.is_symlink() or new.exists():
        if new.is_dir() and not new.is_symlink() and not any(new.iterdir()):
            new.rmdir()
        elif not (new.is_dir() and _same_tree(old, new)):  # same data: an earlier run stopped after copying
            return CONFLICT
    if not new.exists():
        _copy_verified(old, new)
    old.rename(parked)
    _link_and_drop(old, new, parked)
    return MOVED


def _copy_verified(old: Path, new: Path) -> None:
    staging = new.with_name(new.name + ".migrating")
    if staging.exists() or staging.is_symlink():
        _remove(staging)  # left by an interrupted run; ``old`` is still the source
    new.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(old, staging, symlinks=True)
    if not _same_tree(old, staging):
        _remove(staging)
        raise OSError(f"copy of {old} to {staging} does not match the original")
    staging.rename(new)


def _link_and_drop(old: Path, new: Path, parked: Path) -> None:
    old.symlink_to(new, target_is_directory=True)
    shutil.rmtree(parked)


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _same_tree(left: Path, right: Path) -> bool:
    """True when both directories hold the same names, file bytes and symlink targets."""
    return _tree(left) == _tree(right)


def _tree(root: Path) -> dict[str, tuple[str, bytes | str | None]]:
    entries: dict[str, tuple[str, bytes | str | None]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        for name in [*dirnames, *filenames]:
            path = base / name
            rel = str(path.relative_to(root))
            if path.is_symlink():
                entries[rel] = ("link", os.readlink(path))
            elif path.is_dir():
                entries[rel] = ("dir", None)
            else:
                entries[rel] = ("file", path.read_bytes())
    return entries


__all__ = [
    "ABSENT", "CONFLICT", "FOREIGN", "LEGACY_NAMES", "LINKED", "MOVED",
    "legacy_pairs", "migrate_dir", "migrate_legacy_state",
]
