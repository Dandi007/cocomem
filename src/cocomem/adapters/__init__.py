"""Adapters: one per agent whose sessions cocomem can read."""

from __future__ import annotations

import sqlite3
from pathlib import Path, PurePath

from cocomem.adapters.base import Adapter, AnyAdapter, DatabaseAdapter

__all__ = [
    "Adapter",
    "AnyAdapter",
    "DatabaseAdapter",
    "adapter_for",
    "all_adapters",
    "database_raw_path",
    "read_session_text",
]

# The separator of a database path and a session id in a session's ``raw_path``.
_DB_SEPARATOR = "#"


def all_adapters() -> dict[str, AnyAdapter]:
    from cocomem.adapters.antigravity import AntigravityAdapter
    from cocomem.adapters.claude_code import ClaudeCodeAdapter
    from cocomem.adapters.codex import CodexAdapter
    from cocomem.adapters.cursor import CursorAdapter
    from cocomem.adapters.gemini_cli import GeminiCliAdapter
    from cocomem.adapters.opencode import OpencodeAdapter

    adapters: list[AnyAdapter] = [
        ClaudeCodeAdapter(),
        CodexAdapter(),
        GeminiCliAdapter(),
        OpencodeAdapter(),
        CursorAdapter(),
        AntigravityAdapter(),
    ]
    return {a.agent: a for a in adapters}


def adapter_for(agent: str) -> AnyAdapter:
    try:
        return all_adapters()[agent]
    except KeyError:
        raise ValueError(f"no adapter for agent {agent!r}") from None


def database_raw_path(db: Path | str, session_id: str) -> str:
    """The ``raw_path`` of a session read from a database: where ``read --raw`` finds it."""
    return f"{db}{_DB_SEPARATOR}{session_id}"


def read_session_text(agent: str, raw_path: str) -> bytes:
    """The decoded text of a session, from its ``raw_path``: the JSON Lines that its
    ``seq`` numbers count.

    Raises ``OSError`` when the file, the database or the session in it is gone, and
    whatever the adapter's decoder raises when the bytes cannot be decoded.
    """
    adapter = adapter_for(agent)
    if isinstance(adapter, DatabaseAdapter):
        db, _, session_id = raw_path.rpartition(_DB_SEPARATOR)
        if not db or not Path(db).is_file():
            raise FileNotFoundError(2, "No such file or directory", db or raw_path)
        try:
            data = adapter.export_session(Path(db), session_id)
        except sqlite3.Error as e:
            # Locked, or a schema this cocomem does not know: the session cannot be read now.
            raise OSError(f"the database cannot be read: {e}") from e
        if data is None:
            raise FileNotFoundError(2, "No such session in the database", raw_path)
        return adapter.decode(PurePath(session_id), data)
    path = Path(raw_path)
    return adapter.decode(PurePath(raw_path), path.read_bytes())
