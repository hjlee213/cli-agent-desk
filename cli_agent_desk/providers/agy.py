"""agy (Antigravity CLI) provider: conversation listing, transcripts, quota and launch environment.

Everything that knows agy's on-disk layout lives here: the ``conversation_summaries.db``
SQLite schema, ``brain/<id>/.system_generated/logs/transcript.jsonl`` and the
``ai-usage/agy.json`` quota cache. Loaders stay defensive: a missing, locked or corrupt
file yields an empty result instead of an exception.
"""

from __future__ import annotations

import collections
import json
import os
import re
import sqlite3
import urllib.parse
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

try:
    import fcntl
except ImportError:  # no flock here: no session can be seen as open, so none is marked alive
    fcntl = None

from .._storage import APP_DIR, cache_dir, config_dir as user_config_dir
from ..models import DEFAULT_WINDOW, ContextStats, ConversationSummary, QuotaInfo, TranscriptMessage, canonical_path, parse_time
from .base import RUN_BUSY, RUN_IDLE, LiveSession, TmuxNames, UiLabels

if TYPE_CHECKING:
    from ..active_state import ActiveState

AGY_TMUX = TmuxNames(
    socket="cli-agent-desk-agy",
    session="agy-desk",
    in_tmux_env="CLI_AGENT_DESK_AGY_IN_TMUX",
    new_title="new agy session",
    option_prefix="agy",
    bin_name="desk-agy",
)

AGY_LABELS = UiLabels(
    provider="agy",
    quota_title="Quota (agy.json)",
    run_status="Run status",
    cache_read="Cache read",
    accent_sgr="38;5;39",  # blue
    accent_tmux="colour39",
    glyph="⋂",
    glyph_sgr="38;5;39",
    brand_name="agy",
    brand_art=(  # an arch of seven blocks; the gradient runs blue -> green -> red along the path
        ("38;5;43", "38;5;41", "38;5;148"),
        ("38;5;39", "", "38;5;208"),
        ("38;5;33", "", "38;5;196"),
    ),
)

AGY_DATA_DIR = Path.home() / ".gemini" / "antigravity-cli"
DB_PATH = AGY_DATA_DIR / "conversation_summaries.db"
PRESENCE_DIR = AGY_DATA_DIR / "presence"  # one <conv_id>.lock per open agy session, held with flock
CONVERSATIONS_DIR = AGY_DATA_DIR / "conversations"  # one <conv_id>.db per conversation, written only by its own agy
BRAIN_DIR = AGY_DATA_DIR / "brain"
AI_USAGE_CACHE = cache_dir() / "ai-usage" / "agy.json"

RUNNING_STATUS = "CASCADE_RUN_STATUS_RUNNING"
# CortexStepStatus values in conversations/<id>.db while a step is still active:
# 1=PENDING, 2=RUNNING (including background tasks), 8=GENERATING.
_ACTIVE_STEP_STATUSES = (1, 2, 8)



# Context-window estimates by model-name prefix; anything else uses DEFAULT_WINDOW.
MODEL_WINDOWS: tuple[tuple[str, int], ...] = (
    ("claude-", 200_000),
    ("gpt-oss-", 128_000),
)

_CONVERSATION_SQL = """
SELECT conversation_id, title, preview, step_count, last_modified_time,
       workspace_uris, status, project_id, parent_conversation_id{not_fully_idle}
FROM conversation_summaries
WHERE killed = 0{children}
ORDER BY last_modified_time DESC
LIMIT ?
"""
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.DOTALL)
_WRAPPER_RE = re.compile(r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?</\1>", re.DOTALL)


def first_line(text: object) -> str:
    if not isinstance(text, str):
        return ""
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def decode_workspace(raw: object) -> str:
    """Return the first workspace in a ``workspace_uris`` JSON array as a plain path."""
    try:
        uris = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ""
    if isinstance(uris, str):
        uris = [uris]
    if not isinstance(uris, list):
        return ""
    for uri in uris:
        if not isinstance(uri, str) or not uri:
            continue
        path = uri[len("file://"):] if uri.startswith("file://") else uri
        return canonical_path(urllib.parse.unquote(path))
    return ""


def _to_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _is_truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return False


def _sqlite_ro_uri(db_path: Path) -> str:
    return f"file:{urllib.parse.quote(str(db_path))}?mode=ro"


def _conversations_dir(db_path: Path, conversations_dir: Path | None) -> Path:
    if conversations_dir is not None:
        return Path(conversations_dir)
    return CONVERSATIONS_DIR if Path(db_path) == DB_PATH else Path(db_path).parent / "conversations"


def has_active_step(conv_id: str, conversations_dir: Path = CONVERSATIONS_DIR) -> bool:
    """True when ``conversations/<conv_id>.db`` has a pending, running (including background task) or generating step.

    A DB that exists but cannot be read now (locked, busy, corrupt) also counts as True: its session is not shown idle.
    """
    if not conv_id or "/" in conv_id or conv_id in (".", ".."):
        return False
    db_file = Path(conversations_dir) / f"{conv_id}.db"
    if not db_file.is_file():
        return False
    conn = None
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_file), uri=True, timeout=0.5)
        placeholders = ",".join("?" for _ in _ACTIVE_STEP_STATUSES)
        row = conn.execute(
            f"SELECT 1 FROM steps WHERE status IN ({placeholders}) LIMIT 1",
            _ACTIVE_STEP_STATUSES,
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return True  # unknown, so busy: an open session must not look idle and be reclaimed
    finally:
        if conn is not None:
            conn.close()


def summary_readable(db_path: Path) -> bool:
    """False when the summary DB exists but cannot be read now (locked, busy or unreadable). A missing DB is readable."""
    if not Path(db_path).is_file():
        return True
    conn = None
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(Path(db_path)), uri=True, timeout=0.5)
        conn.execute("SELECT 1 FROM conversation_summaries LIMIT 1").fetchall()
        return True
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()


def live_lock_ids(presence_dir: Path = PRESENCE_DIR) -> frozenset[str]:
    """Conversation ids whose ``presence/<id>.lock`` is held by an open agy session.

    Each lock is only probed: it is taken and released at once, read-only, so agy's own hold is never disturbed.
    """
    if fcntl is None:
        return frozenset()
    try:
        lock_files = list(Path(presence_dir).glob("*.lock"))
    except OSError:
        return frozenset()
    held: set[str] = set()
    for path in lock_files:
        try:
            with path.open("rb") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    held.add(path.stem)
                    continue
                fcntl.flock(handle, fcntl.LOCK_UN)
        except OSError:
            continue
    return frozenset(held)


def presence_pids(presence_dir: Path = PRESENCE_DIR, proc_root: Path = Path("/proc")) -> dict[str, int]:
    """Map conversation id to the pid holding its presence lock, found through ``<proc_root>/<pid>/fd``.

    A child can inherit the descriptor, so when several pids hold one lock the lowest wins: the agent starts first.
    """
    try:
        presence_prefix = str(Path(presence_dir).resolve()) + os.sep
    except (OSError, RuntimeError):
        presence_prefix = str(presence_dir) + os.sep
    try:
        processes = list(Path(proc_root).iterdir())
    except OSError:
        return {}
    result: dict[str, int] = {}
    for proc in processes:
        if not proc.name.isdigit():
            continue
        pid = int(proc.name)
        try:
            descriptors = list((proc / "fd").iterdir())
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                target = os.readlink(descriptor)
            except OSError:
                continue
            if target.startswith(presence_prefix) and target.endswith(".lock"):
                conv_id = Path(target).stem
                if conv_id not in result or pid < result[conv_id]:
                    result[conv_id] = pid
    return result


def load_conversations(
    db_path: Path = DB_PATH,
    include_children: bool = False,
    limit: int = 200,
    *,
    presence_dir: Path | None = None,
    conversations_dir: Path | None = None,
) -> list[ConversationSummary]:
    """Return non-killed conversations, newest first, opened read-only.

    ``is_alive`` is true for a conversation whose session is open (presence lock held) or busy.
    A conversation counts as running when ``status`` says RUNNING, when ``not_fully_idle`` is set
    (e.g. a background task, subagent or timer outliving the agent turn), or—for an open session—when
    its own ``conversations/<id>.db`` (or a child conversation's) still has an active step, which
    survives another ``agy`` process's startup reconciliation resetting ``conversation_summaries.db``.
    ``presence_dir`` and ``conversations_dir`` default to agy's own folders, or sibling folders
    beside a custom ``db_path``.
    """
    if not Path(db_path).is_file():
        return []
    if presence_dir is None:
        presence_dir = PRESENCE_DIR if Path(db_path) == DB_PATH else Path(db_path).parent / "presence"
    conv_dir = _conversations_dir(Path(db_path), conversations_dir)
    alive = live_lock_ids(presence_dir)
    children = "" if include_children else " AND (parent_conversation_id IS NULL OR parent_conversation_id = '')"
    conn = None
    child_rows: list[tuple] = []
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(Path(db_path)), uri=True, timeout=1.0)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
        nfi_col = ", not_fully_idle" if "not_fully_idle" in columns else ", 0"
        rows = conn.execute(
            _CONVERSATION_SQL.format(not_fully_idle=nfi_col, children=children),
            (int(limit),),
        ).fetchall()
        if alive:
            placeholders = ",".join("?" for _ in alive)
            child_rows = conn.execute(
                f"SELECT conversation_id, parent_conversation_id, status{nfi_col} "
                f"FROM conversation_summaries "
                f"WHERE killed = 0 AND parent_conversation_id IN ({placeholders})",
                tuple(alive),
            ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()

    active_parents: set[str] = set()
    for child_id, parent_id, child_status, child_nfi in child_rows:
        parent_key = str(parent_id or "")
        if not parent_key or parent_key in active_parents:
            continue
        if (
            "RUNNING" in str(child_status or "")
            or _is_truthy(child_nfi)
            or has_active_step(str(child_id or ""), conv_dir)
        ):
            active_parents.add(parent_key)

    conversations: list[ConversationSummary] = []
    for row in rows:
        conversation_id = str(row[0] or "")
        if not conversation_id:
            continue
        preview = str(row[2] or "")
        title = first_line(row[1]) or first_line(preview) or conversation_id[:8]
        status = str(row[6] or "")
        not_fully_idle = _is_truthy(row[9])
        is_locked = conversation_id in alive
        is_busy = (
            ("RUNNING" in status)
            or not_fully_idle
            or (is_locked and (conversation_id in active_parents or has_active_step(conversation_id, conv_dir)))
        )
        effective_status = RUNNING_STATUS if (is_busy and "RUNNING" not in status) else status
        conversations.append(
            ConversationSummary(
                conversation_id=conversation_id,
                title=title,
                preview=preview,
                step_count=_to_int(row[3]),
                last_modified_time=parse_time(row[4]),
                workspace_path=decode_workspace(row[5]),
                project_id=str(row[7] or ""),
                status=effective_status,
                parent_conversation_id=str(row[8] or ""),
                is_alive=is_locked or is_busy,
                provider="agy",
            )
        )
    return conversations


def agy_env(base: Mapping[str, str] | None = None, *, termux: bool | None = None) -> dict[str, str]:
    """Environment for spawning ``agy``: ensure ``TERMUX_VERSION`` only on Termux."""
    from .. import data  # looked up at call time so tests can patch cli_agent_desk.data.is_termux

    env = dict(os.environ if base is None else base)
    if data.is_termux(env) if termux is None else termux:
        env.setdefault("TERMUX_VERSION", "1")
    return env


def clean_user_text(raw: str) -> str:
    """Strip agy's ``<USER_REQUEST>`` / metadata wrappers from a user prompt."""
    match = _USER_REQUEST_RE.search(raw)
    if match:
        return match.group(1).strip()
    if "<USER_REQUEST>" in raw:
        return raw.split("<USER_REQUEST>", 1)[1].strip()
    return _WRAPPER_RE.sub("", raw).strip()


def estimate_window(model: str) -> int:
    lowered = model.lower()
    for prefix, window in MODEL_WINDOWS:
        if lowered.startswith(prefix):
            return window
    return DEFAULT_WINDOW


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _tool_names(calls: object) -> tuple[str, ...]:
    if not isinstance(calls, list):
        return ()
    return tuple(
        str(call["name"])
        for call in calls
        if isinstance(call, dict) and isinstance(call.get("name"), str) and call["name"]
    )


def transcript_file(conv_id: str, brain_dir: Path = BRAIN_DIR) -> Path | None:
    """The transcript file of a conversation; None for an id that would leave the brain directory."""
    if not conv_id or "/" in conv_id or conv_id in (".", ".."):
        return None
    return Path(brain_dir) / conv_id / ".system_generated" / "logs" / "transcript.jsonl"


def load_transcript(
    conv_id: str,
    brain_dir: Path = BRAIN_DIR,
    max_messages: int | None = 30,
    stats_only: bool = False,
) -> tuple[list[TranscriptMessage], ContextStats]:
    """Return the last ``max_messages`` messages (all of them when None) plus context stats for one conversation.

    ``stats_only`` skips building messages (the Right pane only needs the stats), so it
    returns ``[]`` for the messages.
    """
    stats = ContextStats(conversation_id=conv_id)
    path = transcript_file(conv_id, brain_dir)
    if path is None or not path.is_file():
        return [], stats

    messages: collections.deque[TranscriptMessage] = collections.deque(maxlen=None if max_messages is None else max(0, max_messages))
    turns = 0
    model = ""
    latest_tokens: dict | None = None
    last_time: datetime | None = None
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                kind = entry.get("type")
                step = _to_int(entry.get("step_index"), -1)
                stamp = parse_time(entry.get("created_at"))
                if kind == "USER_INPUT":
                    turns += 1
                    text = "" if stats_only else clean_user_text(_text(entry.get("content")))
                    if text:
                        messages.append(TranscriptMessage(step, "user", text, stamp))
                elif kind == "PLANNER_RESPONSE":
                    text = "" if stats_only else _text(entry.get("content")).strip()
                    names = () if stats_only else _tool_names(entry.get("tool_calls"))
                    if text:
                        messages.append(TranscriptMessage(step, "assistant", text, stamp, names))
                    elif names:
                        messages.append(TranscriptMessage(step, "tool", "", stamp, names))
                    if isinstance(entry.get("model"), str) and entry["model"]:
                        model = entry["model"]
                    if any(key in entry for key in ("input_tokens", "cache_read_tokens", "output_tokens")):
                        latest_tokens = entry
                else:
                    continue
                if stamp is not None:
                    last_time = stamp
    except OSError:
        pass

    if latest_tokens is None:
        return list(messages), ContextStats(
            conversation_id=conv_id,
            model=model,
            estimated_window=estimate_window(model),
            turn_count=turns,
            last_turn_at=last_time,
        )

    input_tokens = _to_int(latest_tokens.get("input_tokens"))
    cache_read = _to_int(latest_tokens.get("cache_read_tokens"))
    output_tokens = _to_int(latest_tokens.get("output_tokens"))
    context_tokens = input_tokens + cache_read
    window = estimate_window(model)
    stats = ContextStats(
        conversation_id=conv_id,
        model=model,
        input_tokens=input_tokens,
        cache_read_tokens=cache_read,
        output_tokens=output_tokens,
        context_tokens=context_tokens,
        estimated_window=window,
        usage_pct=min(100.0, context_tokens / window * 100.0),
        turn_count=turns,
        last_turn_at=last_time,
        has_data=True,
    )
    return list(messages), stats


def _remaining_pct(entry: object) -> float | None:
    if not isinstance(entry, dict):
        return None
    fraction = entry.get("remaining_fraction")
    if isinstance(fraction, bool) or not isinstance(fraction, (int, float)):
        return None
    return max(0.0, min(100.0, float(fraction) * 100.0))


def load_quota(cache_path: Path = AI_USAGE_CACHE) -> QuotaInfo | None:
    """Summarise the Gemini quota windows written by the ai-usage statusline hook."""
    try:
        data = json.loads(Path(cache_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    quota = data.get("quota") if isinstance(data.get("quota"), dict) else {}
    five_hour = _remaining_pct(quota.get("gemini-5h"))
    weekly = _remaining_pct(quota.get("gemini-weekly"))
    if five_hour is None and weekly is None:
        return None
    updated_at = None
    stamp = data.get("updated_at")
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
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


def resolve_new_conversation(
    conversations: list[ConversationSummary],
    state: ActiveState,
) -> ConversationSummary | None:
    """Pick the conversation a fresh ``agy`` session created after ``launched_at``.

    Candidates are conversations not in ``known_ids`` and touched at or after
    ``launched_at``. Ranking prefers the launched workspace, then RUNNING status,
    then the newest activity.
    """
    launched = parse_time(state.launched_at)
    known = set(state.known_ids)
    candidates = []
    for conv in conversations:
        if state.provider and conv.provider and conv.provider != state.provider:
            continue  # another provider's conversation cannot be the one this session created
        if conv.conversation_id in known or conv.parent_conversation_id:
            continue
        if launched is not None and (conv.last_modified_time is None or conv.last_modified_time < launched):
            continue
        candidates.append(conv)
    if not candidates:
        return None

    def rank(conv: ConversationSummary) -> tuple[bool, bool, datetime]:
        same_workspace = bool(state.workspace_path) and conv.workspace_path == state.workspace_path
        newest = conv.last_modified_time or datetime.min.replace(tzinfo=timezone.utc)
        return (same_workspace, conv.is_running, newest)

    return max(candidates, key=rank)


def transcript_stamp(conv_id: str, brain_dir: Path = BRAIN_DIR) -> tuple[int, int] | None:
    """``(mtime_ns, size)`` of a conversation's transcript; None when it is missing or unreadable."""
    path = Path(brain_dir) / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def live_stamp(
    db_path: Path = DB_PATH,
    presence_dir: Path = PRESENCE_DIR,
    conversations_dir: Path | None = None,
) -> tuple:
    """Moves when the summary DB, any open session's conversation DB, or open locks change; equal otherwise."""
    db = Path(db_path)
    conv_dir = _conversations_dir(db, conversations_dir)
    locked = tuple(sorted(live_lock_ids(presence_dir)))
    conv_stamps = tuple(
        (cid, _file_stamp(conv_dir / f"{cid}.db"), _file_stamp(conv_dir / f"{cid}.db-wal"))
        for cid in locked
    )
    return (_file_stamp(db), _file_stamp(db.with_name(db.name + "-wal")), locked, conv_stamps)


class AgyProvider:
    """agy implementation of ``base.Provider``. Each method delegates to the module functions above."""

    name = "agy"
    command = "agy"
    bin_name = AGY_TMUX.bin_name
    tmux = AGY_TMUX
    labels = AGY_LABELS
    window_title = "Antigravity Desk"
    wm_class = "desk-agy"
    icon_name = "desk-agy"
    state_dir = cache_dir() / APP_DIR / "agy"
    config_dir = user_config_dir() / APP_DIR / "agy"
    quota_path = AI_USAGE_CACHE
    needs_discovery = True
    reports_status_since = True  # status_since is the conversation's last-modified time, see live_states
    db_path = DB_PATH
    brain_dir = BRAIN_DIR  # per-conversation transcripts, read through transcript_stamp
    presence_dir = PRESENCE_DIR
    conversations_dir: Path | None = None
    proc_root = Path("/proc")

    def list_conversations(self, limit: int = 200) -> list[ConversationSummary]:
        return load_conversations(
            db_path=self.db_path,
            limit=limit,
            presence_dir=self.presence_dir,
            conversations_dir=self.conversations_dir,
        )

    def live_states(self) -> dict[str, LiveSession]:
        conversations = self.list_conversations()
        locked = live_lock_ids(self.presence_dir)
        needs_pids = bool(locked) or any(conv.is_running for conv in conversations)
        pids = presence_pids(self.presence_dir, self.proc_root) if needs_pids else {}
        states: dict[str, LiveSession] = {}
        for conv in conversations:
            conv_id = conv.conversation_id
            since = conv.last_modified_time.timestamp() if conv.last_modified_time is not None else None
            if conv.is_running:
                states[conv_id] = LiveSession(RUN_BUSY, status_since=since, pid=pids.get(conv_id))
            elif conv_id in locked:
                states[conv_id] = LiveSession(RUN_IDLE, status_since=since, pid=pids.get(conv_id))
        conv_dir = _conversations_dir(self.db_path, self.conversations_dir)
        unlisted = locked.difference(states)  # open sessions missing from the listing: older, or the summary DB is locked
        readable = not unlisted or summary_readable(self.db_path)  # unreadable summary: background tasks unknown, so busy
        for conv_id in unlisted:
            run_state = RUN_BUSY if not readable or has_active_step(conv_id, conv_dir) else RUN_IDLE
            states[conv_id] = LiveSession(run_state, pid=pids.get(conv_id))
        return states

    def live_stamp(self) -> object | None:
        return live_stamp(self.db_path, self.presence_dir, self.conversations_dir)

    def load_transcript(self, conv_id: str, *, stats_only: bool = False,
                        max_messages: int | None = 30) -> tuple[list[TranscriptMessage], ContextStats]:
        return load_transcript(conv_id, self.brain_dir, max_messages=max_messages, stats_only=stats_only)

    def transcript_path(self, conv_id: str) -> Path | None:
        return transcript_file(conv_id, self.brain_dir)

    def transcript_stamp(self, conv_id: str) -> tuple[int, int] | None:
        return transcript_stamp(conv_id, self.brain_dir)

    def load_quota(self) -> QuotaInfo | None:
        return load_quota()

    def new_argv(self, session_id: str | None = None) -> list[str]:
        return [self.command]  # agy has no session-id flag; the id shows up in the DB after launch

    def resume_argv(self, conv_id: str) -> list[str]:
        return [self.command, "-r", conv_id]

    def child_env(self, base: Mapping[str, str] | None = None) -> dict[str, str]:
        return agy_env(base)

    def clean_user_text(self, raw: str) -> str:
        return clean_user_text(raw)
