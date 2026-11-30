"""Shared fixtures for the test modules (imported as ``from helpers import ...``)."""

from __future__ import annotations

from datetime import datetime, timezone

from agy_tui.data import ConversationSummary

IDLE = "CASCADE_RUN_STATUS_IDLE"
RUNNING = "CASCADE_RUN_STATUS_RUNNING"
DEFAULT_TIME = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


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
    )
