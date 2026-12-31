"""Desk profiles: what one launcher runs and where its files and tmux server live.

``desk-claude`` and ``desk-agy`` each get a profile with one provider (``single_desk``). ``desk-cli``
gets one with every installed provider (``desk_cli_profile``). Workspace panes, state files, layout and
workspace preferences all come from the profile, so one code path serves both kinds of desk.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from ._storage import APP_DIR, cache_dir, config_dir as user_config_dir
from .providers import Provider, get_provider, provider_names
from .providers.base import TmuxNames

DESK_CLI_NAME = "desk-cli"
DESK_CLI_TMUX = TmuxNames(
    socket="cli-agent-desk-cli",  # private tmux server, separate from every single-provider desk
    session="desk-cli",
    in_tmux_env="CLI_AGENT_DESK_CLI_IN_TMUX",
    new_title="new session",
    option_prefix="desk_cli",
    bin_name=DESK_CLI_NAME,
)


@dataclass(frozen=True, eq=False)
class DeskProfile:
    """Everything a desk needs to name itself. ``state_dir`` and ``config_dir`` are duck-typed as a provider's."""

    bin_name: str  # launcher program name, e.g. ``desk-agy``; pane commands re-run ``bin/<bin_name>``
    tmux: TmuxNames
    state_dir: Path
    config_dir: Path
    providers: Mapping[str, Provider]  # every provider the desk shows, in display order
    default_provider: str  # provider that starts new sessions in this run
    window_title: str
    wm_class: str
    icon_name: str

    @property
    def multi(self) -> bool:
        """True when the desk shows more than one provider (only desk-cli)."""
        return len(self.providers) > 1

    @property
    def primary(self) -> Provider:
        return self.providers[self.default_provider]

    def provider(self, name: str | None) -> Provider:
        """The provider called ``name``. An empty or unknown name means the primary one (single-provider records have no name)."""
        return self.providers.get(name or "", self.primary)


def single_desk(provider: Provider) -> DeskProfile:
    """Profile of a desk that runs one provider, with exactly that provider's names and directories."""
    return DeskProfile(
        bin_name=provider.bin_name,
        tmux=provider.tmux,
        state_dir=provider.state_dir,
        config_dir=provider.config_dir,
        providers={provider.name: provider},
        default_provider=provider.name,
        window_title=provider.window_title,
        wm_class=provider.wm_class,
        icon_name=provider.icon_name,
    )


def installed_provider_names(which: Callable[[str], str | None] = shutil.which) -> list[str]:
    """Registered providers whose CLI command is on PATH, in registry order."""
    return [name for name in provider_names() if which(get_provider(name).command)]


def desk_cli_profile(default: str | None = None, which: Callable[[str], str | None] = shutil.which) -> DeskProfile:
    """Profile of desk-cli: every installed provider. ``default`` names the provider for new sessions (first installed when None).

    Raises ValueError when no provider is installed, or when ``default`` is not one of them.
    """
    names = installed_provider_names(which)
    if not names:
        raise ValueError(f"no agent CLI found on PATH (install one of: {', '.join(provider_names())})")
    if default is not None and default not in names:
        raise ValueError(f"provider {default!r} is not installed (installed: {', '.join(names)})")
    return DeskProfile(
        bin_name=DESK_CLI_NAME,
        tmux=DESK_CLI_TMUX,
        state_dir=cache_dir() / APP_DIR / "desk-cli",
        config_dir=user_config_dir() / APP_DIR / "desk-cli",
        providers={name: get_provider(name) for name in names},
        default_provider=default or names[0],
        window_title="CLI Desk",
        wm_class=DESK_CLI_NAME,
        icon_name=DESK_CLI_NAME,
    )
