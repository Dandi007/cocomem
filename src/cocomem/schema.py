"""The store schema: tables, descriptions, version, and the rebuild rules.

The CocoIndex SQLite connector creates and maintains everything in ``store.db`` except one
small table: the six tables (from the row types in ``model``), their secondary indexes, the
full-text index and the views. The pipeline declares all of it from the registries below.
cocomem itself creates only ``meta``, which holds the schema version and the store id.
"""

from __future__ import annotations

import dataclasses
import shutil
import sqlite3
import textwrap
import types
import typing
import uuid
from dataclasses import dataclass
from typing import Any

from cocomem import model
from cocomem.paths import Paths, secure_file, write_private

SCHEMA_VERSION = 3

FTS_TABLE = "events_fts"
FTS_TOKENIZE = "unicode61 remove_diacritics 2 tokenchars '_'"
FTS_TRIGRAM_TABLE = "events_fts_trigram"
FTS_TRIGRAM_TOKENIZE = "trigram"


@dataclass(frozen=True)
class Table:
    name: str
    row: type
    primary_key: tuple[str, ...]
    doc: str


TABLES: tuple[Table, ...] = (
    Table(
        "sessions",
        model.SessionRow,
        ("source", "session_id"),
        "One row per session or subagent transcript.",
    ),
    Table(
        "events",
        model.EventRow,
        ("source", "session_id", "seq", "block"),
        "One row per content block: prompts, answers, tool calls and results. "
        "Full-text search is over events.text.",
    ),
    Table(
        "turns",
        model.TurnRow,
        ("source", "session_id", "turn"),
        "One row per user message and everything the agent did until the next one.",
    ),
    Table(
        "file_touches",
        model.FileTouchRow,
        ("source", "session_id", "seq", "block", "abs_path"),
        "One row per file read, edited or written by a tool call.",
    ),
    Table(
        "commands",
        model.CommandRow,
        ("source", "session_id", "seq", "block"),
        "One row per shell command the agent ran.",
    ),
    Table(
        "links",
        model.LinkRow,
        ("source", "session_id", "kind", "ref"),
        "Pull requests and commits a session produced or mentioned.",
    ),
)

# Secondary indexes: (table, columns). The pipeline declares them through the connector.
INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("sessions", ("session_id",)),
    ("sessions", ("project_id", "last_event_at")),
    ("sessions", ("parent_session_id",)),
    ("events", ("source", "session_id", "turn")),
    ("events", ("kind", "ts")),
    ("events", ("source", "session_id", "call_seq")),
    ("file_touches", ("path",)),
    ("file_touches", ("abs_path",)),
    ("commands", ("program",)),
    ("links", ("kind", "ref")),
)

FTS_BASE_TABLE = "events"
FTS_COLUMNS = ("text",)

# Views: name -> (base table whose target owns the view, SELECT, description).
VIEW_BASE_TABLE = "sessions"
VIEWS: dict[str, tuple[str, str]] = {
    "projects": (
        "SELECT project_id, min(project_name) AS name, count(*) AS n_sessions, "
        "max(last_event_at) AS last_event_at FROM sessions GROUP BY project_id",
        "One row per project, from sessions.",
    ),
    "event_details": (
        "SELECT e.rowid AS event_rowid, e.source, e.session_id, e.seq, e.block, e.turn, e.ts, "
        "e.kind, e.tool, e.text, e.truncated, e.is_error, e.call_seq, e.call_block, "
        "s.agent, s.project_id, s.project_name, s.title AS session_title, "
        "s.parent_session_id, s.branch "
        "FROM events e JOIN sessions s ON s.source = e.source AND s.session_id = e.session_id",
        "events with the project and session of each event. "
        "Join full-text hits with event_details.event_rowid = events_fts.rowid.",
    ),
}

# Every example runs as it is, also on an empty store. Where a session is selected by a
# prefix of its id, the statement starts from ``sessions``, which is small, or from the
# full-text index: ``events`` has no index that starts with ``session_id``.
EXAMPLE_QUERIES: tuple[tuple[str, str], ...] = (
    (
        "The latest thing the user said about a topic, in any project",
        "SELECT d.session_id, d.seq, d.ts, d.project_name, substr(d.text, 1, 300) AS said "
        "FROM events_fts JOIN event_details d ON d.event_rowid = events_fts.rowid "
        "WHERE events_fts MATCH '\"merge queue\"' AND d.kind = 'prompt' "
        "ORDER BY d.ts DESC LIMIT 5",
    ),
    (
        "An exact count: events of one project that mention a word, since a date",
        "SELECT count(*) AS n FROM events_fts "
        "JOIN event_details d ON d.event_rowid = events_fts.rowid "
        "WHERE events_fts MATCH 'flaky' AND d.project_name = 'cocoindex' "
        "AND d.ts >= '2026-11-01'",
    ),
    (
        "Text inside one session and a range of its records",
        "SELECT e.seq, e.kind, substr(e.text, 1, 200) AS text "
        "FROM events_fts JOIN events e ON e.rowid = events_fts.rowid "
        "WHERE events_fts MATCH 'timeout' AND e.session_id LIKE '3f9a1c2b%' "
        "AND e.seq BETWEEN 100 AND 400 ORDER BY e.seq",
    ),
    (
        "Did it happen in this range? Count the rows: here, runs of pytest and how many failed",
        "SELECT count(*) AS runs, count(*) FILTER (WHERE c.ok = 0) AS failed "
        "FROM sessions s JOIN commands c ON c.source = s.source AND c.session_id = s.session_id "
        "WHERE s.session_id LIKE '3f9a1c2b%' AND c.seq BETWEEN 100 AND 400 "
        "AND c.program = 'pytest'",
    ),
    (
        "What a command printed: the tool result that answers its tool call",
        "SELECT c.session_id, c.seq, c.command, c.ok, substr(r.text, 1, 400) AS output "
        "FROM commands c JOIN events r ON r.source = c.source AND r.session_id = c.session_id "
        "AND r.call_seq = c.seq AND r.call_block = c.block "
        "WHERE c.program = 'pytest' AND c.ok = 0 ORDER BY c.ts DESC LIMIT 5",
    ),
    (
        "Which sessions edited a file, and the prompt behind each edit",
        "SELECT f.session_id, f.seq, f.ts, substr(t.prompt, 1, 160) AS prompt "
        "FROM file_touches f "
        "JOIN turns t ON t.source = f.source AND t.session_id = f.session_id AND t.turn = f.turn "
        "WHERE f.path = 'src/app.py' AND f.op IN ('edit', 'write') ORDER BY f.ts DESC LIMIT 20",
    ),
    (
        "Edits of a file that no read of it came before, in the same session",
        "SELECT w.session_id, w.seq, w.ts, w.op, w.via FROM file_touches w "
        "WHERE w.path = 'src/app.py' AND w.op IN ('edit', 'write') AND NOT EXISTS ("
        "SELECT 1 FROM file_touches r WHERE r.source = w.source "
        "AND r.session_id = w.session_id AND r.abs_path = w.abs_path AND r.op = 'read' "
        "AND r.seq < w.seq) ORDER BY w.ts DESC LIMIT 20",
    ),
    (
        "The session behind a pull request",
        "SELECT l.session_id, l.seq, s.title FROM links l JOIN sessions s "
        "ON s.source = l.source AND s.session_id = l.session_id "
        "WHERE l.kind = 'pr' AND l.ref = 'owner/repo#123'",
    ),
)

# What an agent has to know before it writes SQL. Shown near the top of ``describe``.
HOW_TO_QUERY = f"""\
  - events has no project column. For the project or the session title of an event, read
    the view event_details (events joined with sessions).
  - To match text, join the full-text index:
      FROM {FTS_TABLE} JOIN events e ON e.rowid = {FTS_TABLE}.rowid
      WHERE {FTS_TABLE} MATCH '"merge queue"'
    or, with the view:
      FROM {FTS_TABLE} JOIN event_details d ON d.event_rowid = {FTS_TABLE}.rowid
      WHERE {FTS_TABLE} MATCH 'flaky'
    MATCH finds whole words. A phrase goes in double quotes; 'retr*' matches a prefix.
    MATCH ignores punctuation and case: '"rm -rf"' also finds "rm, rf". When the exact text
    matters, keep MATCH and add text LIKE '%rm -rf%' as a second condition: the index
    narrows the rows and LIKE checks them.
  - text LIKE '%...%' alone reads every event. It is only needed for a pattern that starts
    or ends inside a word.
  - A session id can be matched by a prefix: session_id LIKE '7bc80254%'.
  - Times are ISO 8601 strings in UTC, so ts >= '2026-12-01' works. Booleans are 0 or 1.
  - An address is <session id prefix>:<seq>. Read it with: cocomem read <address>"""

# What the store does not hold. Stated plainly, so that a missing row is not read as proof.
LIMITS: tuple[str, ...] = (
    "file_touches has the edits made with the agent's file tools, and edits made through "
    "the shell only when the agent's log reports them (via = 'shell'). A script or a "
    "redirect that rewrites a file may be missing. To be sure, also search the commands of "
    "that range for the path.",
    "file_touches rows with via = 'git' are files that a git command changed on disk "
    "(checkout, pull, merge, rebase). Leave them out when the question is who edited a file.",
    "commands.ok is the exit status of the whole shell command. A failing program behind a "
    "pipe (pytest ... | tail) is recorded as ok.",
    "events.text is cut at 4,000 characters for tool calls and tool results, and at 16,000 "
    "for the other kinds (truncated = 1). Text past the cut is not searchable; "
    "cocomem read <address> --raw shows the whole record.",
    "A message that came through an SDK may be recorded as a prompt although another "
    "session sent it. sessions.started_by is NULL when the log does not say who started "
    "the session.",
    "Old Codex sessions record no commands.",
)


@dataclass(frozen=True)
class Column:
    name: str
    sql_type: str
    nullable: bool
    doc: str


def columns_of(row: type) -> list[Column]:
    hints = typing.get_type_hints(row)
    out: list[Column] = []
    for f in dataclasses.fields(row):
        base, nullable = _unwrap_optional(hints[f.name])
        sql_type = {str: "TEXT", int: "INTEGER"}[base]
        out.append(Column(f.name, sql_type, nullable, str(f.metadata.get("doc", ""))))
    return out


def _unwrap_optional(tp: Any) -> tuple[type, bool]:
    if typing.get_origin(tp) in (typing.Union, types.UnionType):
        args = [a for a in typing.get_args(tp) if a is not type(None)]
        return args[0], True
    return tp, False


def table_named(name: str) -> Table:
    for t in TABLES:
        if t.name == name:
            return t
    raise KeyError(name)


# --- DDL ---------------------------------------------------------------------------------


META_DDL = "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"


def _drop_everything(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
    ).fetchall()
    # The FTS table owns its shadow tables (events_fts_data, ...): drop it first. Triggers and
    # indexes go with their table.
    names = {name for _type, name in rows}
    fts_tables = (FTS_TABLE, FTS_TRIGRAM_TABLE)
    for fts_name in fts_tables:
        if fts_name in names:
            conn.execute(f"DROP TABLE IF EXISTS {fts_name}")
    shadows = tuple(f"{name}_" for name in fts_tables)
    for kind in ("view", "table"):
        for type_, name in rows:
            if type_ == kind and name not in fts_tables and not name.startswith(shadows):
                conn.execute(f'DROP {kind.upper()} IF EXISTS "{name}"')


def reset_schema(conn: sqlite3.Connection) -> str:
    """Drop everything and start an empty store, in one transaction. Returns the new store id.

    Only ``meta`` is created here. The connector creates the tables as soon as the pipeline
    starts, and the indexes, the full-text index and the views when the first scan is done.
    Until then a reader finds a table missing and reports that the index is being built.
    """
    store_id = uuid.uuid4().hex
    conn.execute("BEGIN IMMEDIATE")
    try:
        _drop_everything(conn)
        conn.execute(META_DDL)
        conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        conn.execute("INSERT INTO meta VALUES ('store_id', ?)", (store_id,))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return store_id


def read_meta(conn: sqlite3.Connection) -> dict[str, str]:
    """The ``meta`` table, or nothing when it cannot be read. For readers, which report
    every such store the same way; the daemon looks closer (``ensure_store``)."""
    try:
        return dict(conn.execute("SELECT key, value FROM meta").fetchall())
    except sqlite3.DatabaseError:
        return {}


# --- rebuild rules -----------------------------------------------------------------------


@dataclass(frozen=True)
class StoreState:
    store_id: str
    rebuilt: bool


_BUSY_TIMEOUT_S = 10.0

# SQLite result codes that say the file itself is damaged, and the one a statement gives
# when the file is sound and the schema is not what was expected (no ``meta`` table).
_DAMAGED_CODES = (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT)
_SQL_ERROR_CODE = sqlite3.SQLITE_ERROR


def _open_writer(paths: Paths) -> sqlite3.Connection:
    conn = sqlite3.connect(paths.store_db, isolation_level=None, timeout=_BUSY_TIMEOUT_S)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _primary_code(error: sqlite3.DatabaseError) -> int | None:
    code: int | None = getattr(error, "sqlite_errorcode", None)
    return None if code is None else code & 0xFF


def _stored_meta(paths: Paths) -> dict[str, str] | None:
    """The ``meta`` table of a store file that exists; None when the file is damaged.

    A sound store costs one small query. A store with no ``meta`` table gives no values.
    Only when SQLite cannot say what is wrong does ``PRAGMA quick_check`` decide whether
    the file is damaged, because it reads the whole file. An error that says nothing about
    the file's content (it is locked, or cannot be opened) is raised: such a store is not
    one to delete.
    """
    conn = sqlite3.connect(paths.store_db, isolation_level=None, timeout=_BUSY_TIMEOUT_S)
    try:
        try:
            return dict(conn.execute("SELECT key, value FROM meta").fetchall())
        except sqlite3.DatabaseError as e:
            code = _primary_code(e)
            if code in _DAMAGED_CODES:
                return None
            if code != _SQL_ERROR_CODE:
                raise
        try:
            row = conn.execute("PRAGMA quick_check").fetchone()
        except sqlite3.DatabaseError as e:
            if _primary_code(e) in _DAMAGED_CODES:
                return None
            raise
        return {} if row is not None and row[0] == "ok" else None
    finally:
        conn.close()


@dataclass(frozen=True)
class _Inspection:
    reason: str | None  # why the derived stores must be rebuilt
    store_id: str | None  # of a store that needs no rebuild
    damaged: bool = False  # the store file must be deleted, not emptied


def _inspect(paths: Paths) -> _Inspection:
    marker = "a rebuild was requested or interrupted" if paths.rebuild_marker.exists() else None
    if not paths.store_db.exists():
        return _Inspection(marker or "the store does not exist", None)
    meta = _stored_meta(paths)
    if meta is None:
        return _Inspection(marker or "the store cannot be read", None, damaged=True)
    if marker is not None:
        return _Inspection(marker, None)
    if meta.get("schema_version") != str(SCHEMA_VERSION):
        return _Inspection("the schema version changed", None)
    try:
        engine_id = paths.cocoindex_store_id.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return _Inspection("the CocoIndex state is missing", None)
    store_id = meta.get("store_id")
    if not store_id or engine_id != store_id:
        return _Inspection("the store and the CocoIndex state do not match", None)
    return _Inspection(None, store_id)


def needs_rebuild(paths: Paths) -> str | None:
    """Why the derived stores must be rebuilt, or None when they are consistent.

    Raises ``sqlite3.DatabaseError`` when the store cannot be looked at now: it is locked,
    or cannot be opened.
    """
    return _inspect(paths).reason


def ensure_store(paths: Paths) -> StoreState:
    """Make ``store.db`` ready for the pipeline. Rebuilds both derived stores when needed.

    Only the daemon calls this, at start, before the CocoIndex environment is created.
    After the environment exists, the daemon calls :func:`finish_store`.
    """
    found = _inspect(paths)
    if found.reason is None:
        assert found.store_id is not None  # _inspect gives one with every sound store
        return StoreState(store_id=found.store_id, rebuilt=False)

    write_private(paths.rebuild_marker, found.reason + "\n")
    # An error here leaves the marker, so the next start tries again. Going on would bind
    # what is left of the old CocoIndex state to an empty store.
    try:
        shutil.rmtree(paths.cocoindex_db)
    except FileNotFoundError:
        pass
    if found.damaged:
        for suffix in ("", "-wal", "-shm"):
            paths.store_db.with_name(paths.store_db.name + suffix).unlink(missing_ok=True)
    conn = _open_writer(paths)
    try:
        store_id = reset_schema(conn)
    finally:
        conn.close()
    secure_file(paths.store_db)
    return StoreState(store_id=store_id, rebuilt=True)


def finish_store(paths: Paths, state: StoreState) -> None:
    """Bind the CocoIndex state to the store and clear the rebuild marker."""
    paths.cocoindex_db.mkdir(parents=True, exist_ok=True)
    write_private(paths.cocoindex_store_id, state.store_id + "\n")
    paths.rebuild_marker.unlink(missing_ok=True)


# --- describe ----------------------------------------------------------------------------


def describe_text() -> str:
    lines: list[str] = ['cocomem store schema (SQLite). Query it with: cocomem query "<SQL>"', ""]
    lines.append("HOW TO QUERY")
    lines.extend(HOW_TO_QUERY.splitlines())
    lines.append("")
    lines.append("LIMITS")
    for limit in LIMITS:
        lines.extend(textwrap.wrap(limit, 96, initial_indent="  - ", subsequent_indent="    "))
    lines.append("")
    for t in TABLES:
        lines.append(f"TABLE {t.name}  -- {t.doc}")
        lines.append(f"  primary key: ({', '.join(t.primary_key)})")
        for c in columns_of(t.row):
            null = "" if not c.nullable else " NULL"
            lines.append(f"  {c.name:<18} {c.sql_type}{null:<5} {c.doc}")
        lines.append("")
    for name, (sql, doc) in VIEWS.items():
        lines.append(f"VIEW {name}  -- {doc}")
        lines.append(f"  {sql}")
        lines.append("")
    lines.append(
        f"FULL-TEXT {FTS_TABLE}  -- FTS5 (unicode61) over events.text. "
        f"Join: events.rowid = {FTS_TABLE}.rowid, or event_details.event_rowid = "
        f"{FTS_TABLE}.rowid. Use MATCH, bm25() and snippet()."
    )
    lines.append(
        f"FULL-TEXT {FTS_TRIGRAM_TABLE}  -- FTS5 (trigram) over events.text for CJK and "
        f"substring queries (>=3 chars). Same rowid join as {FTS_TABLE}."
    )
    lines.append("")
    lines.append("EVENT KINDS (events.kind)")
    width = max(len(kind) for kind in model.EVENT_KINDS)
    for kind, doc in model.EVENT_KINDS.items():
        lines.append(f"  {kind:<{width}} {doc}")
    lines.append("")
    lines.append("EXAMPLE QUERIES")
    for title, sql in EXAMPLE_QUERIES:
        lines.append(f"  -- {title}")
        lines.append(f"  {sql}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
