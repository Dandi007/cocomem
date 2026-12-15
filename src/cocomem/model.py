"""Row types of the store, and the types an adapter produces.

The row dataclasses are the single definition of the store schema: ``schema.py`` builds
the DDL and the ``describe`` text from them, and the pipeline declares them as rows.
A field's SQL type comes from its annotation (``str`` -> TEXT, ``int`` -> INTEGER,
``| None`` -> nullable) and its description from ``col(...)``.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any

# --- event kinds -------------------------------------------------------------------------

KIND_PROMPT = "prompt"
KIND_TASK = "task"
KIND_ANSWER = "answer"
KIND_THINKING = "thinking"
KIND_TOOL_CALL = "tool_call"
KIND_TOOL_RESULT = "tool_result"
KIND_INJECTED = "injected"
KIND_SUMMARY = "summary"
KIND_COMMAND = "command"
KIND_FILE_CHANGE = "file_change"
KIND_LINK = "link"
KIND_AGENT_MESSAGE = "agent_message"

EVENT_KINDS: dict[str, str] = {
    KIND_PROMPT: "Text the user typed, in a main session",
    KIND_TASK: "The brief a parent agent gave, in a subagent transcript",
    KIND_ANSWER: "Assistant text",
    KIND_THINKING: "Visible reasoning text or reasoning summary",
    KIND_TOOL_CALL: "One tool call; text is a compact form of the input",
    KIND_TOOL_RESULT: "One tool result",
    KIND_INJECTED: "Text in the user role that the harness wrote: reminders, notifications, "
    "hook output, slash-command records",
    KIND_SUMMARY: "A compaction summary",
    KIND_COMMAND: "A command the log records as run, apart from any tool call (Codex); "
    "is_error is set when it failed",
    KIND_FILE_CHANGE: "A file change the log records, apart from any tool call (Codex)",
    KIND_LINK: "A pull-request link the log records by itself",
    KIND_AGENT_MESSAGE: "Text sent by another agent or another session, not typed by the user",
}

OP_READ = "read"
OP_EDIT = "edit"
OP_WRITE = "write"
OP_DELETE = "delete"

VIA_TOOL = "tool"
VIA_SHELL = "shell"
VIA_GIT = "git"

STARTED_BY_USER = "user"
STARTED_BY_AGENT = "agent"

LINK_PR = "pr"
LINK_COMMIT = "commit"
LINK_URL = "url"


def col(doc: str) -> Any:
    """A row field with a one-line description, shown by ``cocomem describe``."""
    return field(metadata={"doc": doc})


# --- rows --------------------------------------------------------------------------------


@dataclass
class SessionRow:
    source: str = col("Source name from settings.yml")
    session_id: str = col("Session id; unique within a source")
    agent: str = col("'claude-code', 'codex', 'gemini-cli', 'opencode', 'cursor' or 'antigravity'")
    parent_session_id: str | None = col("Set for a subagent transcript")
    agent_name: str | None = col("Name the agent recorded for itself, when present")
    started_by: str | None = col(
        "'user' when a person typed its first prompt, 'agent' when another agent or session "
        "started it; NULL when the log does not say"
    )
    project_id: str = col("'host/owner/repo', or 'path:/abs/root' when there is no remote")
    project_name: str = col("Last component of the project id")
    cwd: str | None = col("Working directory of the session")
    branch: str | None = col("Git branch at the start of the session")
    title: str | None = col("Session title, when the agent recorded one")
    model: str | None = col("Model of the first assistant message")
    started_at: str | None = col("Time of the first event, ISO 8601 UTC")
    last_event_at: str | None = col("Time of the last event, ISO 8601 UTC")
    n_records: int = col("Lines in the file that are JSON objects")
    n_events: int = col("Rows in events for this session")
    n_prompts: int = col("Messages the user typed (0 in a subagent transcript)")
    n_tool_calls: int = col("tool_call events")
    n_unknown_records: int = col("Records of a type the adapter does not know")
    n_bad_lines: int = col("Complete lines that are not a JSON object")
    raw_path: str = col(
        "Absolute path of the session file; for a session read from an agent's database, "
        "the database path, '#' and the session id"
    )
    raw_compressed: int = col("1 when the file is zstd-compressed")


@dataclass
class EventRow:
    source: str = col("Source name")
    session_id: str = col("Session id")
    seq: int = col("Physical line number of the record in the file, from 0")
    block: int = col("Position of the content block in the record, from 0")
    turn: int | None = col("Turn number; NULL before the first prompt")
    ts: str | None = col("Time of the record, ISO 8601 UTC")
    kind: str = col("Event kind; see the list of kinds")
    tool: str | None = col("Tool name, for tool_call and tool_result")
    text: str = col("Text of the event, redacted and capped")
    truncated: int = col("1 when text was cut by the cap")
    is_error: int = col("1 for a failed tool result or command")
    call_seq: int | None = col("On a tool_result: seq of the tool_call it answers")
    call_block: int | None = col("On a tool_result: block of the tool_call it answers")


@dataclass
class TurnRow:
    source: str = col("Source name")
    session_id: str = col("Session id")
    turn: int = col("Turn number, from 0")
    first_seq: int = col("seq of the record that starts the turn")
    last_seq: int = col("seq of the last record of the turn")
    started_at: str | None = col("Time of the first record of the turn")
    ended_at: str | None = col("Time of the last record of the turn")
    prompt: str = col("The prompt or task text that started the turn, redacted and capped")
    answer: str | None = col("Last assistant text of the turn")
    n_tool_calls: int = col("tool_call events in the turn")
    n_files_edited: int = col(
        "Distinct files edited, written or deleted in the turn; not files a git command "
        "changed, and not refused edits"
    )


@dataclass
class FileTouchRow:
    source: str = col("Source name")
    session_id: str = col("Session id")
    seq: int = col("seq of the event that touched the file")
    block: int = col("block of that event")
    abs_path: str = col("Absolute path as the agent used it")
    turn: int | None = col("Turn number")
    ts: str | None = col("Time of the event")
    path: str = col("Path relative to the checkout root when the file is under it, else absolute")
    op: str = col("'read', 'edit', 'write' or 'delete'")
    ok: int | None = col("1 the change was applied, 0 it failed, NULL when no result was recorded")
    via: str = col(
        "'tool' for a file tool; 'shell' for a change a shell command made, recorded only "
        "when the agent's log reports it; 'git' for files a git command changed on disk "
        "(checkout, pull, merge, rebase, reset, stash): nobody edited those"
    )


@dataclass
class CommandRow:
    source: str = col("Source name")
    session_id: str = col("Session id")
    seq: int = col("seq of the event that ran the command")
    block: int = col("block of that event")
    turn: int | None = col("Turn number")
    ts: str | None = col("Time of the event")
    command: str = col("The command text, redacted and capped")
    program: str = col("First word, after a leading 'cd <dir> &&' and environment assignments")
    ok: int | None = col("1 succeeded, 0 failed, NULL when no result was recorded")


@dataclass
class LinkRow:
    source: str = col("Source name")
    session_id: str = col("Session id")
    kind: str = col("'pr', 'commit' or 'url'")
    ref: str = col("'owner/repo#123', a commit hash, or a URL")
    seq: int = col("seq of the first event that mentions it")
    ts: str | None = col("Time of that event")


@dataclass
class SessionRows:
    """Everything one session contributes to the store."""

    session: SessionRow
    events: list[EventRow]
    turns: list[TurnRow]
    file_touches: list[FileTouchRow]
    commands: list[CommandRow]
    links: list[LinkRow]


# --- adapter output ----------------------------------------------------------------------


@dataclass
class RawBlock:
    """One content block of a record, before normalization."""

    kind: str
    text: str
    tool: str | None = None
    tool_call_id: str | None = None
    tool_input: dict[str, Any] | None = None  # for tool_call
    is_error: bool = False
    changes: list[tuple[str, str]] | None = None  # for file_change: (absolute path, op)
    link: tuple[str, str] | None = None  # for link: (kind, ref)
    # On a tool_result: files the log says the shell command changed, as (absolute path, op).
    shell_changes: list[tuple[str, str]] | None = None
    ok: bool | None = None  # for file_change: whether the log says it was applied
    # On a tool_call, what the call does in a form that does not depend on the agent's tool
    # names. An adapter sets them for the tools of its agent; a Claude Code call leaves them
    # unset and its tool name decides. ``shell_command``: the command line a shell tool ran.
    # ``file_ops``: the files a file tool read or changed, as (path, op); a relative path is
    # resolved against the session's working directory.
    shell_command: str | None = None
    file_ops: list[tuple[str, str]] | None = None


@dataclass
class RawRecord:
    seq: int  # physical line number
    ts: str | None
    blocks: list[RawBlock]


@dataclass
class RawSession:
    """What an adapter reads from one session file."""

    session_id: str
    parent_session_id: str | None = None
    agent_name: str | None = None
    started_by: str | None = None
    cwd: str | None = None
    branch: str | None = None
    repo_url: str | None = None  # when the log records it (Codex)
    title: str | None = None
    model: str | None = None
    records: list[RawRecord] = dataclasses.field(default_factory=list)
    n_records: int = 0
    n_unknown_records: int = 0
    n_bad_lines: int = 0


@dataclass(frozen=True)
class Checkout:
    """Which project a working directory belongs to, and where its checkout starts."""

    project_id: str
    project_name: str
    checkout_root: str | None
