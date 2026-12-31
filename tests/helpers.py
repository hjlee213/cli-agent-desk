"""Shared fixtures for the test modules (imported as ``from helpers import ...``)."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from cli_agent_desk.data import ConversationSummary
from cli_agent_desk.providers.base import UiLabels
from cli_agent_desk.ui import AMBER, GRAY

IDLE = "CASCADE_RUN_STATUS_IDLE"
RUNNING = "CASCADE_RUN_STATUS_RUNNING"
WAITING = "CLAUDE_RUN_STATUS_WAITING"
DEFAULT_TIME = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
STANDARD_SGR = frozenset({0, 1, 2, 7, 31, 32, 33, 34, 35, 36})  # the 16-colour attributes and colours the renderer uses


def isolate_user_config() -> None:
    """``setUpModule`` for modules whose tests reach the shared pins file (a sweep, a switch, a pin): ``XDG_CONFIG_HOME``
    points at a temporary directory for the module, so no test reads or writes the user's real pins.json."""
    tmp = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(tmp.cleanup)
    patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp.name})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def skip_state_migration() -> None:
    """``setUpModule`` for modules whose tests run ``main()`` on a launch path: keeps it off the real ~/.cache, ~/.config and pins file."""
    patcher = mock.patch("cli_agent_desk.__main__.migrate_legacy_state", return_value=[])
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    isolate_user_config()


def palette_violations(code: str, labels: UiLabels) -> list[str]:
    """Parameters of one SGR sequence (``ESC[...m``) that are neither standard 16-colour values nor a 256-colour
    code the provider may paint with: its accent, the meta-line gray, the waiting amber, or one of its mascot blocks."""
    allowed = {labels.accent_sgr, GRAY, AMBER, *(cell for row in labels.brand_art for cell in row if cell)}
    tokens = [token for token in code[2:-1].split(";") if token]
    bad: list[str] = []
    index = 0
    while index < len(tokens):
        if ";".join(tokens[index:index + 3]) in allowed:  # a 256-colour code is the triple 38;5;N
            index += 3
            continue
        if int(tokens[index]) not in STANDARD_SGR:
            bad.append(tokens[index])
        index += 1
    return bad


def conv(
    cid: str,
    ws: str,
    title: str = "Title",
    status: str = IDLE,
    step_count: int = 3,
    last_modified_time: datetime | None = DEFAULT_TIME,
    preview: str = "",
    project_id: str = "",
    parent_conversation_id: str = "",
    waiting_for: str | None = None,
    is_alive: bool = False,
) -> ConversationSummary:
    return ConversationSummary(
        conversation_id=cid,
        title=title,
        preview=preview,
        step_count=step_count,
        last_modified_time=last_modified_time,
        workspace_path=ws,
        project_id=project_id,
        status=status,
        parent_conversation_id=parent_conversation_id,
        waiting_for=waiting_for,
        is_alive=is_alive,
    )
