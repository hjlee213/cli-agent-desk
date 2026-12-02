"""Per-agent providers. Each module owns one CLI's storage layout and launch details.

``get_provider`` is the registry behind ``--provider``. Every entry point falls back to
``DEFAULT_PROVIDER`` when it is given no provider, so existing callers keep agy.
"""

from __future__ import annotations

from collections.abc import Callable

from .agy import AgyProvider
from .base import Provider
from .claude import ClaudeProvider

DEFAULT_PROVIDER = "agy"

_FACTORIES: dict[str, Callable[[], Provider]] = {
    "agy": AgyProvider,
    "claude": ClaudeProvider,
}


def provider_names() -> tuple[str, ...]:
    return tuple(_FACTORIES)


def get_provider(name: str = DEFAULT_PROVIDER) -> Provider:
    factory = _FACTORIES.get(name)
    if factory is None:
        raise ValueError(f"unknown provider {name!r}; known providers: {', '.join(provider_names())}")
    return factory()


__all__ = ["DEFAULT_PROVIDER", "Provider", "get_provider", "provider_names"]
