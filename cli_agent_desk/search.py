"""Conversation text search: a raw-bytes prefilter per transcript file, then a match on the cleaned message text.

Each provider supplies its transcript path (``Provider.transcript_path``) and its parsed messages
(``Provider.load_transcript(max_messages=None)``). The matching lives here, so every desk and provider shares it.
``BodySearch`` runs it on a worker thread and hands the finished result back to the UI thread.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .models import TranscriptMessage

CHUNK_BYTES = 4 * 1024 * 1024  # the prefilter reads a transcript in chunks of this size
MAX_SPELLINGS = 16  # most case spellings built for one query; a longer query is cut to its leading part (see byte_forms)
SNIPPET_LEAD = 6  # characters shown before the match in a result line, so a narrow sidebar still shows it
SNIPPET_WIDTH = 100  # longest result line, in characters
SENTENCE_BREAK = re.compile(r"[.!?](?=\s|$)|[。！？\n]")  # a full stop counts only before a space, so "parser.py" is one sentence
SEARCHED_ROLES = ("user", "assistant")  # only what was typed and what was answered: never tool calls or their output

Key = tuple[str, str]  # (provider name, conversation id)
Source = tuple[Key, Callable[[], Path | None], Callable[[], list[TranscriptMessage]]]  # key, locate the file, parse it


def byte_forms(query: str) -> set[bytes]:
    """The byte strings a match of ``query`` can take in a raw transcript, lower-cased the way the file is.

    A message is stored as UTF-8 or with JSON escapes (quotes, backslashes, control characters, ``\\uXXXX`` for
    non-ASCII), so each spelling is tried both ways. ASCII letters match without regard to case because the file is
    lower-cased; a cased non-ASCII letter keeps its case in the bytes, so both of its cases are tried.

    The spellings are counted before they are built. Past MAX_SPELLINGS only the leading part of the query that fits is
    used: a match of the whole query contains that part too, so the prefilter may say "maybe" but never miss a match.
    """
    spellings = {""}
    for char in query:
        options = {char} if char.isascii() else {char.lower(), char.upper()}
        if len(spellings) * len(options) > MAX_SPELLINGS:
            break
        spellings = {done + option for done in spellings for option in options}
    forms: set[bytes] = set()
    for text in spellings:
        for spelled in (text, json.dumps(text, ensure_ascii=False)[1:-1], json.dumps(text)[1:-1]):
            forms.add(spelled.encode("utf-8").lower())
    return forms


def raw_may_match(path: Path, forms: Collection[bytes], cancelled: Callable[[], bool] = lambda: False) -> bool:
    """True when one of ``forms`` occurs in the file. The file is read in chunks; the tail of each chunk is kept so a
    form that straddles two chunks is still found. False when the file cannot be read or ``cancelled`` says to stop."""
    overlap = max(map(len, forms)) - 1
    tail = b""
    try:
        with path.open("rb") as handle:
            while not cancelled():
                chunk = handle.read(CHUNK_BYTES)
                if not chunk:
                    return False
                data = (tail + chunk).lower()
                if any(form in data for form in forms):
                    return True
                tail = data[-overlap:] if overlap else b""
    except OSError:
        pass
    return False


def _pattern(query: str) -> re.Pattern[str]:
    return re.compile(re.escape(query.strip()), re.IGNORECASE)


def find_match(messages: Iterable[TranscriptMessage], query: str) -> int | None:
    """Index of the newest user or assistant message whose text contains ``query``; None when no message does."""
    pattern = _pattern(query)
    found = None
    for index, message in enumerate(messages):
        if message.role in SEARCHED_ROLES and pattern.search(message.text):
            found = index
    return found


def snippet(text: str, query: str) -> str:
    """The sentence around the first match of ``query`` in ``text``, cut to about SNIPPET_WIDTH characters and
    starting a few characters before the match, so the match shows even when the row is narrow."""
    found = _pattern(query).search(text)
    start, end = found.span() if found else (0, 0)
    breaks = list(SENTENCE_BREAK.finditer(text))
    left = max((mark.end() for mark in breaks if mark.end() <= start), default=0)
    right = next((mark.end() for mark in breaks if mark.start() >= end), len(text))
    begin = max(left, start - SNIPPET_LEAD)
    finish = max(end, min(right, begin + SNIPPET_WIDTH))
    body = " ".join(text[begin:finish].split())
    return ("…" if begin > 0 else "") + body + ("…" if finish < len(text) else "")


def search_transcripts(query: str, sources: Iterable[Source], cancelled: Callable[[], bool] = lambda: False) -> dict[Key, str]:
    """Sources whose messages contain ``query``, each with the snippet of its newest match.

    Each file is prefiltered as raw bytes; only the files that hit are parsed and confirmed on the cleaned text.
    Stops early, with the hits found so far, once ``cancelled`` is true.
    """
    needle = query.strip()
    hits: dict[Key, str] = {}
    if not needle:
        return hits
    forms = byte_forms(needle)
    for key, locate, load in sources:
        if cancelled():
            break
        path = locate()
        if path is None or not raw_may_match(path, forms, cancelled):
            continue
        messages = load()
        index = find_match(messages, needle)
        if index is not None:
            hits[key] = snippet(messages[index].text, needle)
    return hits


@dataclass(eq=False)
class _Run:
    query: str
    cancelled: threading.Event = field(default_factory=threading.Event)


class BodySearch:
    """One search at a time, on a worker thread.

    ``start`` and ``cancel`` drop the run in progress: its result is never handed out, and its thread stops at the
    next file. The worker only stores its result and calls ``notify`` (which wakes the UI loop); it never touches UI
    state. The UI thread collects a finished result with ``take``.
    """

    def __init__(self, notify: Callable[[], None] = lambda: None) -> None:
        self._notify = notify
        self._lock = threading.Lock()
        self._run: _Run | None = None  # the run in progress; None when idle
        self._result: tuple[str, dict[Key, str]] | None = None  # (query, hits) of a finished run, not taken yet
        self._thread: threading.Thread | None = None

    @property
    def busy(self) -> bool:
        return self._run is not None

    def start(self, query: str, sources: Iterable[Source]) -> None:
        self.cancel()
        run = _Run(query)
        thread = threading.Thread(target=self._work, args=(run, list(sources)), daemon=True)
        with self._lock:
            self._run = run
            self._thread = thread
        thread.start()

    def cancel(self) -> None:
        with self._lock:
            if self._run is not None:
                self._run.cancelled.set()
            self._run = None
            self._result = None

    def take(self) -> tuple[str, dict[Key, str]] | None:
        """The finished result, handed out once; None while a run is in progress or after a cancel."""
        with self._lock:
            result, self._result = self._result, None
        return result

    def join(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _work(self, run: _Run, sources: list[Source]) -> None:
        try:
            hits = search_transcripts(run.query, sources, run.cancelled.is_set)
        except Exception:  # a transcript the parser cannot handle must not leave the search "running" forever
            hits = {}
        with self._lock:
            if run.cancelled.is_set():
                return
            self._result = (run.query, hits)
            self._run = None
        self._notify()
