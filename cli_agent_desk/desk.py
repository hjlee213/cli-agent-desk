"""Desk profiles: what one launcher runs and where its files and tmux server live.

``desk-claude`` and ``desk-agy`` each get a profile with one provider (``single_desk``). ``desk-cli``
gets one with every installed provider (``desk_cli_profile``). Workspace panes, state files, layout and
workspace preferences all come from the profile, so one code path serves both kinds of desk.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from ._storage import APP_DIR, atomic_write_json, cache_dir, config_dir as user_config_dir
from .data import WORKSPACE_SORTS
from .providers import Provider, get_provider, provider_names
from .providers.base import TmuxNames, UiLabels

DESK_CLI_NAME = "desk-cli"
LAYOUT_COLUMNS = "columns"  # sidebar | centre | context, side by side
LAYOUT_BOTTOM = "bottom"  # sidebar | centre on top, the context pane a full-width strip underneath
PIN_LIFETIME_ALWAYS = "always"  # a pin lasts until it is unpinned (the default)
PIN_LIFETIME_RUNNING = "running"  # a pin lasts while the desk's tmux server runs (see ``pins.flip_pin``)
PIN_LIFETIMES = (PIN_LIFETIME_ALWAYS, PIN_LIFETIME_RUNNING)
CONFIG_FILE = "config.json"  # in each desk's config directory; the keys are read by ``read_settings``
ACCENTS: dict[str, tuple[str, str]] = {  # the chrome accent colours: name -> (SGR parameters, tmux colour)
    "green": ("38;5;35", "colour35"),
    "red": ("38;5;160", "colour160"),
    "gray": ("38;5;245", "colour245"),
    "blue": ("38;5;39", "colour39"),
    "magenta": ("38;5;169", "colour169"),
}
DEFAULT_ACCENT = "green"  # desk-cli's chrome accent
BRAND_ACCENT = "brand"  # a single-provider desk's own accent: the provider's colour (its UiLabels accent)
DESK_CLI_TMUX = TmuxNames(
    socket="cli-agent-desk-cli",  # private tmux server, separate from every single-provider desk
    session="desk-cli",
    in_tmux_env="CLI_AGENT_DESK_CLI_IN_TMUX",
    new_title="new session",
    option_prefix="desk_cli",
    bin_name=DESK_CLI_NAME,
)


def accent_colours(name: str, labels: UiLabels) -> tuple[str, str]:
    """(SGR parameters, tmux colour) of the chrome accent ``name``. BRAND_ACCENT is the provider's own colour; an unknown name means the default."""
    if name == BRAND_ACCENT:
        return labels.accent_sgr, labels.accent_tmux
    return ACCENTS.get(name, ACCENTS[DEFAULT_ACCENT])


def desk_labels(labels: UiLabels, accent: str = BRAND_ACCENT) -> UiLabels:
    """``labels`` as the desk shows them, with the chrome accent ``accent`` names. Glyph and mascot colours stay the provider's own."""
    sgr, tmux = accent_colours(accent, labels)
    return replace(labels, accent_sgr=sgr, accent_tmux=tmux)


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
    viewer: bool = False  # the centre pane shows a transcript viewer until a CLI is resumed (every desk built by this module)
    layout: str = LAYOUT_COLUMNS  # LAYOUT_BOTTOM puts the context pane under the sidebar and centre
    accent: str = DEFAULT_ACCENT  # BRAND_ACCENT or a name in ``ACCENTS``: the chrome accent the desk starts with
    single: bool = False  # one provider only (desk-claude, desk-agy): its own colour, and no provider controls or New provider setting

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


def single_desk(provider: Provider, layout: str = LAYOUT_BOTTOM, accent: str = BRAND_ACCENT) -> DeskProfile:
    """Profile of a desk that runs one provider: its names, directories and config.json, shown like desk-cli.

    ``layout`` and ``accent`` are the settings this run starts with (the defaults when config.json has none).
    """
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
        viewer=True,
        layout=layout,
        accent=accent,
        single=True,
    )


def installed_provider_names(which: Callable[[str], str | None] = shutil.which) -> list[str]:
    """Registered providers whose CLI command is on PATH, in registry order."""
    return [name for name in provider_names() if which(get_provider(name).command)]


def desk_cli_config_dir() -> Path:
    """Directory of desk-cli's ``config.json``; the same path ``desk_cli_profile`` reports as its ``config_dir``."""
    return user_config_dir() / APP_DIR / "desk-cli"


@dataclass(frozen=True)
class DeskSettings:
    """What config.json saves for desk-cli. A field is None when the file lacks it or holds a value of the wrong type or range."""

    layout: str | None = None  # LAYOUT_COLUMNS or LAYOUT_BOTTOM
    interval: float | None = None  # auto-refresh seconds, at least 1
    mascot: bool | None = None  # the Right pane's provider mascot
    accent: str | None = None  # a name in ``ACCENTS``, or BRAND_ACCENT (single-provider desks)
    idle_ttl: float | None = None  # minutes a parked conversation may sit idle, 0 or more (0: no age rule)
    idle_cap: int | None = None  # parked idle conversations kept, 0 or more
    default_provider: str | None = None  # provider for new sessions; ``read_default_provider`` checks it is installed
    pin_lifetime: str | None = None  # PIN_LIFETIMES: how long a conversation pinned from now on stays pinned
    show_full_path: bool | None = None  # the workspace dropdown shows each workspace's full path under its name
    workspace_sort: str | None = None  # WORKSPACE_SORTS: the order of the workspace selector
    scrollbar: bool | None = None  # the scrollbars of the workspace selector and the conversation list; on unless false
    auto_exit: bool | None = None  # the desk stops itself after 5 min with no live conversation pane and no input; off unless true
    centre_margin: int | None = None  # blank columns per side of the centre, 0 for none; see ``tmux_launcher.CENTRE_KEEP``


def read_config(config_dir: Path) -> dict[str, object]:
    """config.json as a dict; empty when the file is missing, unreadable, not JSON or not an object."""
    try:
        data = json.loads((config_dir / CONFIG_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _number(data: Mapping[str, object], key: str, minimum: float, integer: bool = False) -> float | None:
    value = data.get(key)
    kinds: tuple[type, ...] = (int,) if integer else (int, float)
    if isinstance(value, bool) or not isinstance(value, kinds) or not math.isfinite(value) or value < minimum:
        return None
    return value


def read_settings(config_dir: Path) -> DeskSettings:
    """The saved desk-cli settings. A wrong value reads as missing, so the caller falls back to its default."""
    data = read_config(config_dir)
    layout, accent, provider = data.get("layout"), data.get("accent"), data.get("default_provider")
    mascot, lifetime, full_path = data.get("mascot"), data.get("pin_lifetime"), data.get("show_full_path")
    sort, scroll, auto = data.get("workspace_sort"), data.get("scrollbar"), data.get("auto_exit")
    return DeskSettings(
        layout=layout if layout in (LAYOUT_COLUMNS, LAYOUT_BOTTOM) else None,
        interval=_number(data, "interval", 1),
        mascot=mascot if isinstance(mascot, bool) else None,
        accent=accent if isinstance(accent, str) and (accent in ACCENTS or accent == BRAND_ACCENT) else None,
        idle_ttl=_number(data, "idle_ttl", 0),
        idle_cap=_number(data, "idle_cap", 0, integer=True),
        default_provider=provider if isinstance(provider, str) else None,
        pin_lifetime=lifetime if isinstance(lifetime, str) and lifetime in PIN_LIFETIMES else None,
        show_full_path=full_path if isinstance(full_path, bool) else None,
        workspace_sort=sort if isinstance(sort, str) and sort in WORKSPACE_SORTS else None,
        scrollbar=scroll if isinstance(scroll, bool) else None,
        auto_exit=auto if isinstance(auto, bool) else None,
        centre_margin=_number(data, "centre_margin", 0, integer=True),
    )


def read_default_provider(config_dir: Path, installed: Sequence[str]) -> str | None:
    """The saved ``default_provider`` when it names one of ``installed``.

    None when the file is missing or unreadable, holds no such string, or names a provider that is not installed.
    """
    name = read_settings(config_dir).default_provider
    return name if name in installed else None


def read_provider_filter(config_dir: Path, installed: Sequence[str]) -> tuple[str, ...]:
    """The providers picked in the Agents filter that are in ``installed``, in that order. Unknown names are dropped."""
    saved = read_config(config_dir).get("provider_filter")
    picked = [name for name in saved if isinstance(name, str)] if isinstance(saved, list) else []
    return tuple(name for name in installed if name in picked)


def write_config(config_dir: Path, changes: Mapping[str, object]) -> Path | None:
    """Save ``changes`` into config.json, keeping every other key. The file is replaced atomically.

    A file that is not a JSON object is moved aside to ``config.json.broken-<time>`` before the write, never overwritten.
    Returns that path, or None when nothing was moved.
    """
    path = config_dir / CONFIG_FILE
    data: dict[str, object] = {}
    aside: Path | None = None
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            data = loaded
        else:
            aside = path.with_name(f"{CONFIG_FILE}.broken-{time.strftime('%Y%m%d-%H%M%S')}")
            os.replace(path, aside)
    data.update(changes)
    atomic_write_json(path, data, prefix=".config-")
    return aside


def write_default_provider(config_dir: Path, name: str) -> Path | None:
    """Save ``name`` as ``default_provider``, keeping the other keys (see ``write_config``)."""
    return write_config(config_dir, {"default_provider": name})


def resolve_default_provider(explicit: str | None, installed: Sequence[str], config_dir: Path) -> str:
    """Provider for new sessions this run: ``--provider`` if given, else the configured default when installed, else the first installed."""
    if explicit is not None:
        return explicit
    return read_default_provider(config_dir, installed) or installed[0]


def desk_cli_profile(
    default: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    layout: str = LAYOUT_BOTTOM,
    accent: str = DEFAULT_ACCENT,
) -> DeskProfile:
    """Profile of desk-cli: every installed provider. ``default`` names the provider for new sessions (first installed when None).

    ``layout`` and ``accent`` are the settings this run starts with. Raises ValueError when no provider is installed,
    or when ``default`` is not one of them.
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
        config_dir=desk_cli_config_dir(),
        providers={name: get_provider(name) for name in names},
        default_provider=default or names[0],
        window_title="CLI Desk",
        wm_class=DESK_CLI_NAME,
        icon_name=DESK_CLI_NAME,
        viewer=True,
        layout=layout,
        accent=accent,
    )
