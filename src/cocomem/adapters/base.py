"""The adapter protocols, and the line rules the adapters share."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePath
from typing import Any, Protocol, runtime_checkable

from cocomem.model import KIND_AGENT_MESSAGE, KIND_INJECTED, KIND_TASK, RawSession


class _Reader(Protocol):
    """What every adapter has: where its sessions are, and how one session's text is read."""

    agent: str

    def default_roots(self) -> list[Path]:
        """Source roots that exist on this machine. Used by discovery."""
        ...

    def decode(self, rel_path: PurePath, data: bytes) -> bytes:
        """The text bytes of a session file, given the bytes on disk.

        The text is JSON Lines: one record per line, each line ending with a newline. Line
        ``n`` is the record of ``seq`` ``n``, and ``read --raw`` shows these lines. An
        adapter whose agent writes another form (a whole JSON document, a database) turns
        it into such lines here, or when it exports a session.
        """
        ...

    def parse(self, rel_path: PurePath, data: bytes, path: Path | None = None) -> RawSession:
        """Parse one session. ``data`` is the bytes on disk; ``parse`` decodes them.

        ``path`` is the absolute path the bytes came from, when known. Only an adapter
        whose log leaves something out reads a side file next to it (the project folder
        a Gemini CLI folder stands for); it must parse without one.
        """
        ...


class Adapter(_Reader, Protocol):
    """Turns one session file of one agent into a ``RawSession``.

    A source root is a folder, and each session is a file under it. ``parse`` is a function
    of the path and the bytes, except for a side file it may read (see ``_Reader.parse``):
    the session runs again only when its own file changes, so what a side file says is as
    of the last change of the session. Its source is covered by the pipeline's ingest
    fingerprint, so a change here runs every session again.
    """

    def is_dir_included(self, rel_dir: PurePath) -> bool:
        """Whether to walk into a folder under a source root."""
        ...

    def session_id(self, rel_path: PurePath) -> str | None:
        """The session id of a file under a source root, or None if it is not a session file.

        A function of the path alone. Two forms of one session have the same id.
        """
        ...

    def preference(self, rel_path: PurePath) -> tuple[Any, ...]:
        """Sort key among files with the same session id. The smallest is indexed."""
        ...


@runtime_checkable
class DatabaseAdapter(_Reader, Protocol):
    """Reads the sessions of an agent that keeps all of them in one SQLite database.

    A source root is the database file. ``export_session`` writes one session out as JSON
    Lines, and ``decode`` and ``parse`` take that text, with ``PurePath(session_id)`` as
    the relative path. The database belongs to the agent, which may write to it at any
    time: open it read-only (see :func:`open_database`) and never change it.
    """

    def list_sessions(self, db: Path) -> dict[str, str]:
        """Every session in the database, with a version of each: a text that changes
        whenever anything the export of the session holds changes. Cheap: it is run each
        time the database changes."""
        ...

    def export_session(self, db: Path, session_id: str) -> bytes | None:
        """The session as JSON Lines, or None when the database has no such session."""
        ...


AnyAdapter = Adapter | DatabaseAdapter


def open_database(db: Path, *, timeout_s: float = 5.0) -> sqlite3.Connection:
    """A read-only connection to an agent's SQLite database.

    Read-only, not immutable: the agent writes to the database while cocomem reads it, and
    an immutable connection would not see what is in its write-ahead log.
    """
    uri = f"{db.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout_s, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def epoch_ms_to_iso(value: object) -> str | None:
    """An epoch time in milliseconds as UTC ISO 8601 with milliseconds, the form the store
    keeps; None for a value that is not such a time."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return None
    try:
        moment = datetime.fromtimestamp(value / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def jsonl(records: Iterable[Any]) -> bytes:
    """JSON Lines text of the records: one compact JSON value per line."""
    return b"".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        for record in records
    )


class DecodeError(ValueError):
    """The bytes of a session file cannot be decoded, for example a corrupt zstd frame."""


@dataclass(frozen=True)
class Line:
    seq: int  # physical line number, from 0
    obj: dict[str, Any] | None  # None when the line is not a JSON object
    blank: bool = False  # an empty line; not counted as a bad line


def iter_lines(data: bytes) -> Iterator[Line]:
    """Split a JSONL file into complete lines.

    - ``seq`` counts every newline-terminated line, whether or not it parses.
    - Bytes after the last newline are a record still being written; they are ignored.
    - Invalid JSON, or a JSON value that is not an object, gives ``obj=None``: a bad line.
      So does a line that is nested too deeply to parse.
    - A blank line gives ``obj=None`` and ``blank=True``; it is not a bad line.
    - Lines are decoded as UTF-8 with invalid bytes replaced, and a lone surrogate from a
      JSON escape is replaced too, so every string of ``obj`` can be encoded as UTF-8.
    """
    end = data.rfind(b"\n")
    if end < 0:
        return
    for seq, raw in enumerate(data[:end].split(b"\n")):
        obj: dict[str, Any] | None = None
        stripped = raw.strip()
        if stripped:
            value = parse_json(stripped.decode("utf-8", errors="replace"))
            if isinstance(value, dict):
                obj = value
        yield Line(seq=seq, obj=obj, blank=not stripped)


def iter_records(data: bytes, raw: RawSession) -> Iterator[tuple[int, dict[str, Any]]]:
    """The records of a file: each line that is a JSON object, with its line number.

    Counts the records and the bad lines on ``raw`` as it goes.
    """
    for line in iter_lines(data):
        if line.obj is not None:
            raw.n_records += 1
            yield line.seq, line.obj
        elif not line.blank:
            raw.n_bad_lines += 1


_LONE_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def parse_json(text: str) -> Any:
    """The value of a JSON text from a session file, or None when it cannot be parsed.

    A text that is not valid JSON, or is nested too deeply, gives None. A ``\\ud83d``
    escape with no pair parses to a lone surrogate, which no UTF-8 encoder accepts, so
    the store would refuse the whole session; each one is replaced by U+FFFD here.
    """
    try:
        value = json.loads(text)
        # The parser joins a valid pair into one character, so a surrogate that is left
        # is alone. Only a text with such an escape needs the walk.
        if "\\ud" in text or "\\uD" in text:
            value = _replace_lone_surrogates(value)
    except (ValueError, RecursionError):
        return None
    return value


def _replace_lone_surrogates(value: Any) -> Any:
    if isinstance(value, str):
        return _LONE_SURROGATE_RE.sub("\ufffd", value)
    if isinstance(value, dict):
        return {
            _replace_lone_surrogates(key): _replace_lone_surrogates(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_replace_lone_surrogates(item) for item in value]
    return value


def read_raw_lines(data: bytes, first: int, last: int) -> list[tuple[int, str]]:
    """Lines ``first``..``last`` (inclusive) of a file, as text, for ``read --raw``.

    Only complete lines count, as in :func:`iter_lines`. The file is walked from one newline
    to the next and the walk stops after ``last``, so the cost is the lines that are read,
    not a copy of the whole file.
    """
    out: list[tuple[int, str]] = []
    pos = 0
    seq = 0
    while seq <= last:
        end = data.find(b"\n", pos)
        if end < 0:
            break  # what is left has no newline yet: a record still being written
        if seq >= first:
            out.append((seq, data[pos:end].decode("utf-8", errors="replace")))
        pos = end + 1
        seq += 1
    return out


# --- text in the user role ---------------------------------------------------------------
# The harness often puts its own text in front of what the user typed, in the same string.

_OPEN_TAG_RE = re.compile(r"<([A-Za-z][\w-]*)(?:\s[^<>]*)?>")
_BLANK_LINE_RE = re.compile(r"\n[ \t\r]*\n")
_REFERENCED_SESSION_HEADER = "[Referenced session:"
_SESSION_MESSAGE_HEADER = "[Message from session:"
_T3_DELEGATED_LINE_RE = re.compile(
    r'^\[T3 Code: the agent in T3 thread "[^"\r\n]+" sent this message, not the user\.\]'
    r"[ \t]*(?:\r?\n|$)"
)
_T3_INSTR_OPEN = "<t3_code_instructions>"
_T3_INSTR_CLOSE = "</t3_code_instructions>"
_T3_USER_REQ_OPEN = "<user_request>"


def _is_t3_delegated_text(start: str) -> bool:
    """True only when ``start`` begins with a genuine T3 delegated header.

    Strips at most one leading ``<t3_code_instructions>...</t3_code_instructions>`` block
    (stopping at the first closing tag so quoted examples inside the user body cannot be
    matched) followed by ``<user_request>``, or a bare leading ``<user_request>``.
    """
    rest = start
    if rest.startswith(_T3_INSTR_OPEN):
        close_idx = rest.find(_T3_INSTR_CLOSE, len(_T3_INSTR_OPEN))
        if close_idx < 0:
            return False
        rest = rest[close_idx + len(_T3_INSTR_CLOSE) :].lstrip()
        if not rest.startswith(_T3_USER_REQ_OPEN):
            return False
        rest = rest[len(_T3_USER_REQ_OPEN) :].lstrip()
    elif rest.startswith(_T3_USER_REQ_OPEN):
        rest = rest[len(_T3_USER_REQ_OPEN) :].lstrip()
    return _T3_DELEGATED_LINE_RE.match(rest) is not None
_INTERRUPT_NOTE = "[Request interrupted by"


@dataclass(frozen=True)
class Wrapper:
    """One piece of harness text at the start of a user-role text."""

    tag: str | None  # None for a "[Referenced session: ...]" header
    content: str  # the text between the tags; the whole header for a header
    raw: str  # the piece as it is in the log


def split_harness_prefix(text: str, tags: frozenset[str]) -> tuple[list[Wrapper], str, str]:
    """Split a user-role text into the harness wrappers at its start and the rest.

    A wrapper is a closed block ``<tag ...>...</tag>`` whose tag is in ``tags``, or a
    paragraph that starts with ``[Referenced session:``, which ends at the first blank
    line (at the end of its first line when no blank line follows). Wrappers are taken one
    after another until the text starts with something else,
    so a tag that is not in ``tags``, or one with no closing tag, stays in the rest.

    Returns the wrappers, the text they cover, and the rest. With no wrapper the rest is
    ``text`` unchanged; otherwise both texts are stripped of surrounding white space.
    """
    wrappers: list[Wrapper] = []
    pos = 0
    while True:
        start = pos
        while start < len(text) and text[start].isspace():
            start += 1
        end: int | None = None
        match = _OPEN_TAG_RE.match(text, start)
        if match is not None and match.group(1) in tags:
            closing = f"</{match.group(1)}>"
            close_at = text.find(closing, match.end())
            if close_at >= 0:
                end = close_at + len(closing)
                wrappers.append(
                    Wrapper(match.group(1), text[match.end() : close_at], text[start:end])
                )
        elif text.startswith(_REFERENCED_SESSION_HEADER, start):
            blank = _BLANK_LINE_RE.search(text, start)
            if blank is not None:
                end = blank.start()
            else:
                # No blank line marks where the header ends. Take its first line only, so
                # that text the user typed under it is not lost with it.
                line_end = text.find("\n", start)
                end = len(text) if line_end < 0 else line_end
            header = text[start:end]
            wrappers.append(Wrapper(None, header, header))
        if end is None:
            break
        pos = end
    if not wrappers:
        return [], "", text
    return wrappers, text[:pos].strip(), text[pos:].strip()


def typed_text_kind(text: str, typed_kind: str) -> str:
    """The kind of a user-role text that no harness wrapper starts.

    ``typed_kind`` is the kind of text the sender of the session typed: a prompt, or a
    task in a session another agent started. A text that starts with a tag or a bracket
    the harness is not known to write is taken as typed.
    """
    start = text.lstrip()
    if start.startswith(_SESSION_MESSAGE_HEADER):
        return KIND_AGENT_MESSAGE
    if _is_t3_delegated_text(start):
        return KIND_TASK
    if start.startswith(_INTERRUPT_NOTE):
        return KIND_INJECTED
    return typed_kind
