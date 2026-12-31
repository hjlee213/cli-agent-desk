"""Claude Code provider: session listing, transcripts, run state, quota and launch environment.

Everything that knows Claude Code's on-disk layout lives here: the
``projects/<encoded-cwd>/<uuid>.jsonl`` session logs, the ``sessions/<pid>.json`` run
markers, the cached model catalog (context windows) and the ``ai-usage/claude.json`` quota
cache. The jsonl format is internal and changes between releases, so every parser skips
unknown types and malformed lines, and a session that cannot be read is left out of the list.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .._storage import APP_DIR, atomic_write_json, cache_dir, config_dir as user_config_dir
from ..models import DEFAULT_WINDOW, ContextStats, ConversationSummary, QuotaInfo, TranscriptMessage, parse_time
from .base import RUN_BACKGROUND, RUN_BUSY, RUN_IDLE, RUN_WAITING, LiveSession, TmuxNames, UiLabels

CLAUDE_TMUX = TmuxNames(
    socket="cli-agent-desk-claude",
    session="claude-desk",
    in_tmux_env="CLI_AGENT_DESK_CLAUDE_IN_TMUX",
    new_title="new claude session",
    option_prefix="claude",
    bin_name="desk-claude",
)

_ORANGE = "38;5;173"  # Claude orange (256-colour, so it also works under TERM=screen-256color)
CLAUDE_LABELS = UiLabels(
    provider="claude",
    quota_title="Quota (claude.json)",
    run_status="Run status",
    cache_read="Cache read",
    accent_sgr=_ORANGE,
    accent_tmux="colour173",
    glyph="✻",
    glyph_sgr=_ORANGE,
    brand_name="claude",
    brand_art=(  # an X of five blocks
        (_ORANGE, "", _ORANGE),
        ("", _ORANGE, ""),
        (_ORANGE, "", _ORANGE),
    ),
)

AI_USAGE_CACHE = cache_dir() / "ai-usage" / "claude.json"
RUNNING_STATUS = "CLAUDE_RUN_STATUS_RUNNING"  # the UI and ``is_running`` / ``is_waiting`` only look for the status words
IDLE_STATUS = "CLAUDE_RUN_STATUS_IDLE"
WAITING_STATUS = "CLAUDE_RUN_STATUS_WAITING"
BACKGROUND_STATUS = "CLAUDE_RUN_STATUS_BACKGROUND"  # idle with a background shell running; no RUNNING/WAITING words, so not busy
WAITING_REASONS = ("input needed", "permission prompt")  # ``waitingFor`` values in a run marker
_LISTED_STATUS = {RUN_BUSY: RUNNING_STATUS, RUN_WAITING: WAITING_STATUS, RUN_BACKGROUND: BACKGROUND_STATUS}
_MARKER_STATES = {"busy": RUN_BUSY, "waiting": RUN_WAITING, "shell": RUN_BACKGROUND}  # ``status`` words in a run marker
SYNTHETIC_MODEL = "<synthetic>"  # placeholder model Claude Code writes for errors and local notices; never real usage
TAIL_BYTES = 256 * 1024  # stats_only reads only this much from the end of a session file
TITLE_MAX = 120
PREVIEW_MAX = 300
INDEX_VERSION = 3  # 3 adds last_active; 2 records the claude root in the index; older files are rebuilt
# Bulky bookkeeping lines. Their ``type`` is the first key, so a prefix test drops them before json.loads.
SKIP_PREFIXES = (
    '{"type":"api-request',
    '{"type":"file-history',
    '{"type":"atis-latch',
    '{"type":"cost-state',
    '{"type":"queue-operation',
)
# Environment that marks the parent Claude Code session; a child must not inherit it, or the centre
# ``claude`` would take itself for a nested child. CLAUDE_CODE_EXECPATH is deliberately not here (a wrapper sets it).
CHILD_ENV_DROP = (
    "CLAUDECODE",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_PID",
)

_SESSION_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_REMINDER_RE = re.compile(r"<(system-reminder|local-command-caveat)>.*?</\1>", re.DOTALL)
_COMMAND_NAME_RE = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
_COMMAND_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
_COMMAND_MESSAGE_RE = re.compile(r"<command-message>.*?</command-message>", re.DOTALL)
# Shell-mode output is dropped, since it is not something the user typed: a bash-input line keeps its command.
_BASH_OUTPUT_RE = re.compile(r"<bash-(?:stdout|stderr)>.*?</bash-(?:stdout|stderr)>", re.DOTALL)
_BASH_INPUT_RE = re.compile(r"<bash-input>(.*?)</bash-input>", re.DOTALL)
# Tags whose text is kept. ``pasted_content`` may carry an attribute on its closing tag too.
_WRAPPER_TAG_RE = re.compile(r"</?(?:command-args|local-command-stdout|pasted_content)\b[^>]*>")


def claude_root() -> Path:
    """Claude Code's config directory: ``$CLAUDE_CONFIG_DIR`` or ``~/.claude``."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def clean_user_text(raw: str) -> str:
    """Reduce a user message to what was typed: drop injected context and show a slash command as ``/name args``."""
    text = _REMINDER_RE.sub("", raw)
    name = _COMMAND_NAME_RE.search(text)
    if name:
        args = _COMMAND_ARGS_RE.search(text)
        command = name.group(1).strip().lstrip("/")
        text = f"/{command} {args.group(1).strip() if args else ''}" if command else ""
    text = _COMMAND_MESSAGE_RE.sub("", text)
    text = _BASH_OUTPUT_RE.sub("", text)  # a shell command shows as "! cmd" (bash-input) without its output
    text = _BASH_INPUT_RE.sub(r"! \1", text)
    text = _WRAPPER_TAG_RE.sub("", text)
    return " ".join(text.split())


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _first_line(text: object) -> str:
    if not isinstance(text, str):
        return ""
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _parse_line(raw: str) -> dict | None:
    line = raw.strip()
    if not line:
        return None
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    return entry if isinstance(entry, dict) else None


def _text_blocks(content: object) -> list[str]:
    """Plain text of a message ``content``: a bare string, or the ``text`` blocks of a block list."""
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    return [
        block["text"]
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ]


def _message(entry: dict) -> dict | None:
    message = entry.get("message")
    return message if isinstance(message, dict) else None


def _user_prompt(entry: dict) -> str:
    """Cleaned text the user typed, or "" for tool results, injected metadata and empty lines."""
    message = _message(entry)
    if entry.get("isMeta") or message is None:
        return ""
    return clean_user_text("\n".join(_text_blocks(message.get("content"))))


def _message_id(entry: dict) -> str:
    message = _message(entry)
    return _text(message.get("id")) if message is not None else ""


def session_files(claude_dir: Path) -> list[Path]:
    """Top-level session logs only: ``projects/<dir>/<uuid>.jsonl``. Subagent logs and non-uuid names are ignored."""
    return sorted(
        path
        for path in (Path(claude_dir) / "projects").glob("*/*.jsonl")
        if _SESSION_ID_RE.match(path.stem) and path.is_file()
    )


def find_session_file(claude_dir: Path, conv_id: str) -> Path | None:
    """The newest ``projects/*/<conv_id>.jsonl``; a non-uuid id never reaches the filesystem."""
    if not _SESSION_ID_RE.match(conv_id):
        return None
    matches = [path for path in (Path(claude_dir) / "projects").glob(f"*/{conv_id}.jsonl") if path.is_file()]
    return max(matches, key=_mtime_ns, default=None)


# ---- session index -------------------------------------------------------------------------

def _scan_session(path: Path) -> dict | None:
    """One pass over a session log: titles, first real prompt, distinct step ids, cwd counts and last message time."""
    custom_title = ai_title = first_prompt = ""
    last_active: float | None = None
    message_ids: set[str] = set()
    cwds: dict[str, int] = {}
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                if raw.startswith(SKIP_PREFIXES):
                    continue
                entry = _parse_line(raw)
                if entry is None:
                    continue
                kind = entry.get("type")
                if kind == "custom-title":
                    custom_title = _text(entry.get("customTitle")) or custom_title
                elif kind == "ai-title":
                    ai_title = _text(entry.get("aiTitle")) or ai_title
                elif kind in ("user", "assistant") and not entry.get("isSidechain"):
                    stamp = parse_time(entry.get("timestamp"))
                    if stamp is not None and (last_active is None or stamp.timestamp() > last_active):
                        last_active = stamp.timestamp()
                    cwd = entry.get("cwd")
                    if isinstance(cwd, str) and cwd:
                        cwds[cwd] = cwds.get(cwd, 0) + 1
                    if kind == "user":
                        if not first_prompt:
                            first_prompt = _clip(_user_prompt(entry), PREVIEW_MAX)
                    elif _message_id(entry):
                        message_ids.add(_message_id(entry))  # streamed lines repeat an id; count distinct ids
    except OSError:
        return None
    return {
        "custom_title": custom_title,
        "ai_title": ai_title,
        "first_prompt": first_prompt,
        "steps": len(message_ids),
        "cwds": cwds,
        "last_active": last_active,
    }


def _root_key(claude_dir: Path) -> str:
    """Absolute claude root as recorded in the index. An index written for another root is never reused."""
    return os.path.abspath(Path(claude_dir))


def index_file_name(claude_dir: Path) -> str:
    """``index.json`` for the default ``~/.claude`` root; any other root gets its own ``index-<hash>.json``."""
    root = _root_key(claude_dir)
    if root == os.path.abspath(Path.home() / ".claude"):
        return "index.json"
    return f"index-{hashlib.sha256(root.encode('utf-8')).hexdigest()[:12]}.json"


def _read_index(index_path: Path | None, root: str) -> dict:
    if index_path is None:
        return {}
    try:
        data = json.loads(Path(index_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if (
        not isinstance(data, dict)
        or data.get("version") != INDEX_VERSION
        or data.get("root") != root
        or not isinstance(data.get("files"), dict)
    ):
        return {}
    return data["files"]


def index_sessions(claude_dir: Path, index_path: Path | None = None) -> list[tuple[Path, int, dict]]:
    """``(path, mtime_ns, record)`` for every readable session.

    A record is reused while the file's ``(mtime_ns, size)`` is unchanged, so only changed logs
    are parsed. The index is rewritten only when it differs, and it drops entries for deleted files.
    """
    root = _root_key(claude_dir)
    cached = _read_index(index_path, root)
    fresh: dict[str, dict] = {}
    found: list[tuple[Path, int, dict]] = []
    for path in session_files(claude_dir):
        try:
            st = path.stat()
        except OSError:
            continue
        key = path.relative_to(claude_dir).as_posix()
        record = cached.get(key)
        fresh_entry = isinstance(record, dict) and record.get("mtime_ns") == st.st_mtime_ns and record.get("size") == st.st_size
        if not fresh_entry:
            scanned = _scan_session(path)
            if scanned is None:
                continue
            record = {"mtime_ns": st.st_mtime_ns, "size": st.st_size, **scanned}
        fresh[key] = record
        found.append((path, st.st_mtime_ns, record))
    if index_path is not None and fresh != cached:
        try:
            atomic_write_json(Path(index_path), {"version": INDEX_VERSION, "root": root, "files": fresh}, prefix="index-")
        except OSError:
            pass  # a cache that cannot be written must not break the listing
    return found


def _dominant_cwd(cwds: object) -> str:
    """The cwd that appears most often in the session; on a tie the one seen first wins."""
    if not isinstance(cwds, dict):
        return ""
    best, best_count = "", 0
    for cwd, count in cwds.items():
        if isinstance(count, int) and count > best_count:
            best, best_count = cwd, count
    return best


# ---- run state -----------------------------------------------------------------------------

def pid_alive(pid: object) -> bool:
    """True when the process exists. EPERM means it exists but belongs to someone else, so it counts as alive."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _run_state(status: str) -> str:
    """A marker status as a run state; anything Claude Code may add later counts as idle."""
    return _MARKER_STATES.get(status, RUN_IDLE)


def _status_seconds(value: object) -> float | None:
    """``statusUpdatedAt`` (epoch milliseconds) in epoch seconds; None when it is not a finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value / 1000


_STATE_RANK = {RUN_IDLE: 0, RUN_BACKGROUND: 1, RUN_WAITING: 2, RUN_BUSY: 3}


def live_sessions(claude_dir: Path) -> dict[str, LiveSession]:
    """``sessionId -> LiveSession`` for run markers whose process is still alive.

    A marker without a string ``status`` is skipped. Missing or mistyped optional fields read as None.
    """
    live: dict[str, LiveSession] = {}
    for marker in sorted((Path(claude_dir) / "sessions").glob("*.json")):
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        session_id, status, pid = data.get("sessionId"), data.get("status"), data.get("pid")
        if not (isinstance(session_id, str) and isinstance(status, str) and pid_alive(pid)):
            continue
        state = _run_state(status)
        waiting_for = data.get("waitingFor")
        known = live.get(session_id)
        if known is not None and _STATE_RANK[known.status] > _STATE_RANK[state]:
            continue  # the same conversation open twice: the busier process speaks for it, so neither is reclaimed early
        live[session_id] = LiveSession(
            status=state,
            waiting_for=waiting_for if state == RUN_WAITING and waiting_for in WAITING_REASONS else None,
            status_since=_status_seconds(data.get("statusUpdatedAt")),
            pid=pid,
        )
    return live


def busy_session_ids(claude_dir: Path) -> set[str]:
    """Sessions Claude Code reports as ``busy`` in a live process: the RUNNING state."""
    return {session_id for session_id, live in live_sessions(claude_dir).items() if live.status == RUN_BUSY}


def live_stamp(claude_dir: Path) -> tuple:
    """Moves when a run marker is created, removed or rewritten. Only stat calls: no marker is read."""
    sessions = Path(claude_dir) / "sessions"
    try:
        stamp: list = [sessions.stat().st_mtime_ns]
    except OSError:
        stamp = [None]
    for marker in sorted(sessions.glob("*.json")):
        try:
            st = marker.stat()
        except OSError:
            continue
        stamp.append((marker.name, st.st_mtime_ns, st.st_size))
    return tuple(stamp)


# ---- conversations -------------------------------------------------------------------------

def _last_active(record: dict, mtime_ns: int) -> float:
    """Epoch seconds of a session's last message, or its log's mtime when no message carries a timestamp."""
    stamp = _number(record.get("last_active"))
    return stamp if stamp is not None else mtime_ns / 1_000_000_000

def load_conversations(
    claude_dir: Path,
    index_path: Path | None = None,
    limit: int = 200,
) -> list[ConversationSummary]:
    """Sessions with at least one real user prompt, newest first."""
    live = live_sessions(claude_dir)
    conversations: list[ConversationSummary] = []
    seen: set[str] = set()
    # The log's mtime also moves when Claude Code opens or closes a session and appends bookkeeping
    # lines, so the last message's own timestamp orders the list; the mtime only backs a log without one.
    sessions = sorted(
        ((path, _last_active(record, mtime_ns), record) for path, mtime_ns, record in index_sessions(claude_dir, index_path)),
        key=lambda item: item[1],
        reverse=True,
    )
    for path, active, record in sessions:
        if len(conversations) >= limit:
            break
        session_id = path.stem
        first_prompt = _text(record.get("first_prompt"))
        if not first_prompt or session_id in seen:
            continue
        seen.add(session_id)
        title = (
            _first_line(record.get("custom_title"))
            or _first_line(record.get("ai_title"))
            or _first_line(first_prompt)
        )
        state = live.get(session_id)
        conversations.append(
            ConversationSummary(
                conversation_id=session_id,
                title=_clip(title, TITLE_MAX) or session_id[:8],
                preview=first_prompt,
                step_count=_count(record.get("steps")),
                last_modified_time=datetime.fromtimestamp(active, tz=timezone.utc),
                workspace_path=_dominant_cwd(record.get("cwds")),
                project_id=path.parent.name,
                status=IDLE_STATUS if state is None else _LISTED_STATUS.get(state.status, IDLE_STATUS),
                parent_conversation_id="",
                waiting_for=None if state is None else state.waiting_for,
                is_alive=state is not None,
                status_since=(None if state is None or state.status_since is None
                              else datetime.fromtimestamp(state.status_since, tz=timezone.utc)),
                provider="claude",
            )
        )
    return conversations


# ---- transcripts and context stats ---------------------------------------------------------

@dataclass(eq=False)
class _Reply:
    """One assistant message. Claude Code writes its content blocks over several lines that share a message id."""

    stamp: datetime | None
    texts: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    tool_ids: set[str] = field(default_factory=set)


@dataclass
class _Scan:
    items: list = field(default_factory=list)  # TranscriptMessage for users, _Reply for assistant messages
    replies: dict[str, _Reply] = field(default_factory=dict)
    turns: int = 0
    model: str = ""
    usage: dict | None = None  # usage of the last real assistant line
    last_time: datetime | None = None


def _scan_transcript(lines: Iterable[str], build: bool) -> _Scan:
    scan = _Scan()
    for raw in lines:
        if raw.startswith(SKIP_PREFIXES):
            continue
        entry = _parse_line(raw)
        if entry is None or entry.get("isSidechain"):
            continue
        kind = entry.get("type")
        if kind == "user":
            _scan_user(scan, entry, build)
        elif kind == "assistant":
            _scan_assistant(scan, entry, build)
    return scan


def _scan_user(scan: _Scan, entry: dict, build: bool) -> None:
    text = _user_prompt(entry)
    if not text:
        return
    stamp = parse_time(entry.get("timestamp"))
    scan.turns += 1
    if stamp is not None:
        scan.last_time = stamp
    if build:
        scan.items.append(TranscriptMessage(len(scan.items), "user", text, stamp))


def _scan_assistant(scan: _Scan, entry: dict, build: bool) -> None:
    message = _message(entry)
    if message is None:
        return
    stamp = parse_time(entry.get("timestamp"))
    if stamp is not None:
        scan.last_time = stamp
    model, usage = message.get("model"), message.get("usage")
    if model != SYNTHETIC_MODEL:
        if isinstance(model, str) and model:
            scan.model = model
        if isinstance(usage, dict):
            scan.usage = usage
    if not build:
        return
    key = _message_id(entry)
    reply = scan.replies.get(key) if key else None
    if reply is None:
        reply = _Reply(stamp)
        if key:
            scan.replies[key] = reply
        scan.items.append(reply)
    reply.stamp = stamp or reply.stamp
    content = message.get("content")
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            text = block["text"].strip()
            if text and text not in reply.texts:
                reply.texts.append(text)
        elif block.get("type") == "tool_use" and isinstance(block.get("name"), str) and block["name"]:
            tool_id = block.get("id") if isinstance(block.get("id"), str) else None
            if tool_id is None or tool_id not in reply.tool_ids:
                reply.tools.append(block["name"])
                if tool_id is not None:
                    reply.tool_ids.add(tool_id)


def _build_messages(scan: _Scan) -> list[TranscriptMessage]:
    messages: list[TranscriptMessage] = []
    for item in scan.items:
        if isinstance(item, TranscriptMessage):
            messages.append(item)
            continue
        text = "\n".join(item.texts)
        if text or item.tools:
            role = "assistant" if text else "tool"
            messages.append(TranscriptMessage(len(messages), role, text, item.stamp, tuple(item.tools)))
    return messages


def load_model_windows(claude_dir: Path) -> dict[str, int]:
    """``model id -> max_input_tokens`` from Claude Code's cached model catalog. Exact ids only, no prefix rules."""
    windows: dict[str, int] = {}
    for path in sorted((Path(claude_dir) / "cache" / "model-catalog").glob("*.json"), key=_mtime_ns):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        catalog = data.get("catalog") if isinstance(data, dict) else None
        config = catalog.get("config") if isinstance(catalog, dict) else None
        models = config.get("models") if isinstance(config, dict) else None
        for model in models if isinstance(models, list) else []:
            if not isinstance(model, dict) or not isinstance(model.get("id"), str):
                continue
            runtime = model.get("runtime")
            window = _count(runtime.get("max_input_tokens")) if isinstance(runtime, dict) else 0
            if window > 0:
                windows[model["id"]] = window
    return windows


def _tail_lines(path: Path, nbytes: int = TAIL_BYTES) -> list[str]:
    """Lines of the last ``nbytes`` of the file. The first line is dropped when the read starts mid-file."""
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        start = max(0, size - nbytes)
        handle.seek(start)
        data = handle.read()
    lines = data.decode("utf-8", errors="replace").split("\n")
    return lines[1:] if start > 0 else lines


def _read_scan(path: Path, *, tail: bool, build: bool) -> _Scan | None:
    try:
        if tail:
            return _scan_transcript(_tail_lines(path), build)
        with path.open(encoding="utf-8", errors="replace") as handle:
            return _scan_transcript(handle, build)
    except OSError:
        return None


def _stats(conv_id: str, scan: _Scan, windows: Mapping[str, int]) -> ContextStats:
    window = windows.get(scan.model, DEFAULT_WINDOW) if scan.model else DEFAULT_WINDOW
    usage = scan.usage
    if usage is None:
        return ContextStats(
            conversation_id=conv_id,
            model=scan.model,
            estimated_window=window,
            turn_count=scan.turns,
            last_turn_at=scan.last_time,
        )
    input_tokens = _count(usage.get("input_tokens"))
    cache_read = _count(usage.get("cache_read_input_tokens"))
    cache_creation = _count(usage.get("cache_creation_input_tokens"))
    output_tokens = _count(usage.get("output_tokens"))
    context_tokens = input_tokens + cache_read + cache_creation
    return ContextStats(
        conversation_id=conv_id,
        model=scan.model,
        input_tokens=input_tokens,
        cache_read_tokens=cache_read,
        output_tokens=output_tokens,
        context_tokens=context_tokens,
        estimated_window=window,
        usage_pct=min(100.0, context_tokens / window * 100.0),
        turn_count=scan.turns,
        last_turn_at=scan.last_time,
        has_data=True,
    )


def load_transcript(
    conv_id: str,
    claude_dir: Path,
    *,
    max_messages: int | None = 30,
    stats_only: bool = False,
) -> tuple[list[TranscriptMessage], ContextStats]:
    """The last ``max_messages`` messages (all of them when None) plus context stats for one session.

    ``stats_only`` builds no messages and reads only the tail of the log. It falls back to a full
    read when the tail holds no assistant usage line. In tail mode ``turn_count`` only counts the
    prompts in that tail; the Right pane does not show it.
    """
    path = find_session_file(claude_dir, conv_id)
    if path is None:
        return [], ContextStats(conversation_id=conv_id)
    scan = _read_scan(path, tail=True, build=False) if stats_only else None
    if scan is None or scan.usage is None:
        scan = _read_scan(path, tail=False, build=not stats_only)
    if scan is None:
        return [], ContextStats(conversation_id=conv_id)
    stats = _stats(conv_id, scan, load_model_windows(claude_dir))
    if stats_only:
        return [], stats
    messages = _build_messages(scan)
    return (messages if max_messages is None else messages[len(messages) - max(0, max_messages):]), stats


def transcript_stamp(claude_dir: Path, conv_id: str) -> tuple[int, int] | None:
    """``(mtime_ns, size)`` of the session log; None when it is missing or unreadable."""
    path = find_session_file(claude_dir, conv_id)
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


# ---- quota ---------------------------------------------------------------------------------

def _window_remaining(window: object, now: float) -> float | None:
    """Remaining percent of one rate-limit window. A window whose reset time has passed is back at 100%."""
    if not isinstance(window, dict):
        return None
    resets_at = _number(window.get("resets_at"))
    if resets_at is not None and resets_at <= now:
        return 100.0
    used = _number(window.get("used_pct"))
    if used is None:
        return None
    return max(0.0, min(100.0, 100.0 - used))


def load_quota(cache_path: Path = AI_USAGE_CACHE, now: float | None = None) -> QuotaInfo | None:
    """Summarise the 5-hour and weekly windows written by the ai-usage statusline hook."""
    try:
        data = json.loads(Path(cache_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    current = time.time() if now is None else now
    five_hour = _window_remaining(data.get("five_hour"), current)
    weekly = _window_remaining(data.get("seven_day"), current)
    if five_hour is None and weekly is None:
        return None
    updated_at = None
    stamp = _number(data.get("updated_at"))
    if stamp is not None:
        try:
            updated_at = datetime.fromtimestamp(stamp, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            updated_at = None
    model = data.get("model")
    return QuotaInfo(
        model=model if isinstance(model, str) else None,
        five_hour_remaining_pct=five_hour,
        weekly_remaining_pct=weekly,
        updated_at=updated_at,
    )


# ---- launch --------------------------------------------------------------------------------

def claude_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy of the environment with the parent session's markers removed. CLAUDE_CODE_EXECPATH is kept."""
    env = dict(os.environ if base is None else base)
    for key in CHILD_ENV_DROP:
        env.pop(key, None)
    return env


class ClaudeProvider:
    """Claude Code implementation of ``base.Provider``. ``claude_dir`` defaults to ``$CLAUDE_CONFIG_DIR`` or ``~/.claude``."""

    name = "claude"
    command = "claude"
    bin_name = CLAUDE_TMUX.bin_name
    tmux = CLAUDE_TMUX
    labels = CLAUDE_LABELS
    window_title = "Claude Desk"
    wm_class = "desk-claude"
    icon_name = "desk-claude"
    needs_discovery = False  # ``--session-id`` names the new session up front
    reports_status_since = True  # run markers carry ``statusUpdatedAt``

    def __init__(
        self,
        claude_dir: Path | None = None,
        state_dir: Path | None = None,
        quota_path: Path | None = None,
    ) -> None:
        self.claude_dir = Path(claude_dir) if claude_dir is not None else claude_root()
        self.state_dir = Path(state_dir) if state_dir is not None else cache_dir() / APP_DIR / "claude"
        self.index_path = self.state_dir / index_file_name(self.claude_dir)  # one index per claude root
        self.config_dir = user_config_dir() / APP_DIR / "claude"
        self.quota_path = Path(quota_path) if quota_path is not None else AI_USAGE_CACHE

    def list_conversations(self, limit: int = 200) -> list[ConversationSummary]:
        return load_conversations(self.claude_dir, self.index_path, limit=limit)

    def running_ids(self) -> set[str]:
        return busy_session_ids(self.claude_dir)

    def live_states(self) -> dict[str, LiveSession]:
        return live_sessions(self.claude_dir)

    def live_stamp(self) -> tuple:
        return live_stamp(self.claude_dir)

    def load_transcript(
        self, conv_id: str, *, stats_only: bool = False, max_messages: int | None = 30
    ) -> tuple[list[TranscriptMessage], ContextStats]:
        return load_transcript(conv_id, self.claude_dir, stats_only=stats_only, max_messages=max_messages)

    def transcript_path(self, conv_id: str) -> Path | None:
        return find_session_file(self.claude_dir, conv_id)

    def transcript_stamp(self, conv_id: str) -> tuple[int, int] | None:
        return transcript_stamp(self.claude_dir, conv_id)

    def load_quota(self) -> QuotaInfo | None:
        return load_quota(self.quota_path)

    def new_argv(self, session_id: str | None = None) -> list[str]:
        if session_id:
            return [self.command, "--session-id", session_id]
        return [self.command]

    def resume_argv(self, conv_id: str) -> list[str]:
        return [self.command, "--resume", conv_id]

    def child_env(self, base: Mapping[str, str] | None = None) -> dict[str, str]:
        return claude_env(base)

    def clean_user_text(self, raw: str) -> str:
        return clean_user_text(raw)
