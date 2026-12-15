"""The Antigravity adapter.

A source root is one of Antigravity's data folders: ``~/.gemini/antigravity``, and
``antigravity-cli`` or ``antigravity-ide`` next to it where a version of Antigravity uses
one. A conversation is kept there three times: as a SQLite database of protobuf steps
(``conversations/<id>.db``), and as two transcripts Antigravity writes for its own agents
to read, ``brain/<id>/.system_generated/logs/transcript_full.jsonl`` and, with long texts
cut and the arguments of tool calls as JSON texts, ``transcript.jsonl``. cocomem reads the
transcripts: JSON Lines, one step per line, the same lines in both files.

The transcript does not say where the conversation ran or what it is called. Those are in
``conversation_summaries.db`` of the data folder, a side file ``parse`` reads when it is
given the path. A conversation another one started begins with a message from it, so the
transcript names the parent even where the side file cannot be read.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any, NamedTuple
from urllib.parse import unquote, urlparse

from cocomem.adapters.base import iter_records, open_database, parse_json, typed_text_kind
from cocomem.model import (
    KIND_AGENT_MESSAGE,
    KIND_ANSWER,
    KIND_INJECTED,
    KIND_PROMPT,
    KIND_TASK,
    KIND_THINKING,
    KIND_TOOL_CALL,
    KIND_TOOL_RESULT,
    OP_EDIT,
    OP_READ,
    OP_WRITE,
    STARTED_BY_AGENT,
    STARTED_BY_USER,
    RawBlock,
    RawRecord,
    RawSession,
)

# The data folders of the Gemini home that hold conversations, one per form of Antigravity.
_DATA_FOLDERS = ("antigravity", "antigravity-cli", "antigravity-ide")
_BRAIN = "brain"
_LOGS = (".system_generated", "logs")
# The transcripts of a conversation, the one to read first.
_FULL, _COMPACT = "transcript_full.jsonl", "transcript.jsonl"
TRANSCRIPTS = (_FULL, _COMPACT)
_SUMMARIES = "conversation_summaries.db"

# A step's type and status may come with the prefix of the protobuf enum.
_TYPE_PREFIX = "CORTEX_STEP_TYPE_"
_STATUS_PREFIX = "CORTEX_STEP_STATUS_"
_SOURCE_PREFIX = "CORTEX_STEP_SOURCE_"
_USER_INPUT, _PLANNER, _TOOL_RESULT, _SYSTEM = (
    "USER_INPUT",
    "PLANNER_RESPONSE",
    "GENERIC",
    "SYSTEM_MESSAGE",
)
_TYPED_SOURCE = "USER_EXPLICIT"
# Statuses of a step that did not do what it was asked.
_FAILED_STATUSES = frozenset({"ERROR", "INVALID", "CANCELED", "INTERRUPTED", "HALTED"})

# What the user typed is inside this block; the rest of a user step is Antigravity's.
_REQUEST_OPEN, _REQUEST_CLOSE = "<USER_REQUEST>", "</USER_REQUEST>"
# A system step is a sentence that says so (and names the tag), then the block.
_SYSTEM_OPEN, _SYSTEM_CLOSE = "\n<SYSTEM_MESSAGE>\n", "</SYSTEM_MESSAGE>"
# In the block, a message one conversation sent to another; the sender is its id.
_MESSAGE_RE = re.compile(
    r"\[Message\] (?:timestamp=\S+ )?sender=(\S+) (?:priority=\S+ )?content=(.*)", re.DOTALL
)

_SHELL_TOOL = "run_command"
_FILE_TOOL_OPS = {
    "read_file": OP_READ,
    "view_file": OP_READ,
    "write_file": OP_WRITE,
    "edit_file": OP_EDIT,
}
_PATH_KEYS = ("Path", "AbsolutePath")
# The tool that calls a tool of an MCP server Antigravity has not declared by name.
_MCP_TOOL = "call_mcp_tool"


class _Call(NamedTuple):
    """A tool call of a model step, as a result that answers it needs it."""

    id: str
    tool: str | None


class _Message(NamedTuple):
    """A message one conversation sent to another."""

    sender: str  # the sender's conversation id
    text: str


def _gemini_folder() -> Path:
    """``~/.gemini``: Antigravity's data folders and its configuration are under it."""
    return Path.home() / ".gemini"


class AntigravityAdapter:
    agent = "antigravity"

    def default_roots(self) -> list[Path]:
        home = _gemini_folder()
        return [home / name for name in _DATA_FOLDERS if (home / name / _BRAIN).is_dir()]

    def is_dir_included(self, rel_dir: PurePath) -> bool:
        """Only ``brain/<conversation>/.system_generated/logs``: a conversation's folder
        also holds what the agent wrote and what the user uploaded."""
        parts = rel_dir.parts
        if len(parts) > 4 or (parts and parts[0] != _BRAIN):
            return False
        return parts[2:] == _LOGS[: len(parts[2:])]

    def session_id(self, rel_path: PurePath) -> str | None:
        parts = rel_path.parts
        if (
            len(parts) == 5
            and parts[0] == _BRAIN
            and parts[2:4] == _LOGS
            and parts[4] in TRANSCRIPTS
        ):
            return parts[1]
        return None

    def preference(self, rel_path: PurePath) -> tuple[Any, ...]:
        # The transcript with every text whole over the one with long texts cut.
        name = rel_path.name
        return (TRANSCRIPTS.index(name) if name in TRANSCRIPTS else len(TRANSCRIPTS), name)

    def decode(self, rel_path: PurePath, data: bytes) -> bytes:
        return data

    def parse(self, rel_path: PurePath, data: bytes, path: Path | None = None) -> RawSession:
        session_id = self.session_id(rel_path)
        if session_id is None:
            raise ValueError(f"not an Antigravity transcript: {rel_path}")
        raw = RawSession(session_id=session_id)
        summary = _summary(rel_path, path, session_id)
        raw.title, raw.cwd, raw.agent_name = summary.title, summary.cwd, summary.agent_name
        if summary.parent is not None:
            raw.parent_session_id = summary.parent
            raw.started_by = STARTED_BY_AGENT
        compact = rel_path.name == _COMPACT
        # The tool calls of the last planner step, and the step's index: a result names
        # neither its call nor its tool, only its own index.
        calls: list[_Call] = []
        planner_index: object = None
        n_results = 0
        for seq, obj in iter_records(data, raw):
            step = _enum(obj.get("type"), _TYPE_PREFIX)
            blocks: list[RawBlock]
            if step == _USER_INPUT:
                typed = _enum(obj.get("source"), _SOURCE_PREFIX) == _TYPED_SOURCE
                typed_kind = KIND_TASK if raw.started_by == STARTED_BY_AGENT else KIND_PROMPT
                blocks = _user_blocks(obj, typed_kind, typed)
                if raw.started_by is None and any(b.kind == KIND_PROMPT for b in blocks):
                    raw.started_by = STARTED_BY_USER
            elif step == _PLANNER:
                blocks, calls = _planner_blocks(obj, seq, compact)
                planner_index, n_results = obj.get("step_index"), 0
                if raw.model is None:
                    raw.model = _str(obj.get("model"))
            elif step == _TOOL_RESULT:
                call = _call_of(calls, planner_index, obj.get("step_index"), n_results)
                n_results += 1
                blocks = [_result_block(obj, call)]
            elif step == _SYSTEM:
                message = _message(obj)
                if message is not None and not raw.records and raw.started_by is None:
                    # A conversation that begins with a message was started by its sender.
                    raw.parent_session_id, raw.started_by = message.sender, STARTED_BY_AGENT
                blocks = _system_blocks(obj, message, raw.parent_session_id)
            else:
                raw.n_unknown_records += 1
                continue
            if blocks:
                raw.records.append(
                    RawRecord(seq=seq, ts=_str(obj.get("created_at")), blocks=blocks)
                )
        return raw


# --- steps ---------------------------------------------------------------------------------


def _user_blocks(step: dict[str, Any], typed_kind: str, typed: bool) -> list[RawBlock]:
    """What the user typed, and the text Antigravity sent with it.

    A user step is ``<USER_REQUEST>`` with the typed text, then blocks of Antigravity's own
    (the time, a changed setting). A step the user did not type is all Antigravity's.
    """
    content = _str(step.get("content")) or ""
    if not typed:
        return [RawBlock(kind=KIND_INJECTED, text=content)] if content.strip() else []
    start = content.find(_REQUEST_OPEN)
    # The last closing tag: the typed text may hold one, and what follows it never does.
    end = content.rfind(_REQUEST_CLOSE)
    if start < 0 or end < start:
        request, rest = content.strip(), ""
    else:
        request = content[start + len(_REQUEST_OPEN) : end].strip()
        rest = (content[:start] + content[end + len(_REQUEST_CLOSE) :]).strip()
    blocks: list[RawBlock] = []
    if request:
        blocks.append(RawBlock(kind=typed_text_kind(request, typed_kind), text=request))
    if rest:
        blocks.append(RawBlock(kind=KIND_INJECTED, text=rest))
    return blocks


def _message(step: dict[str, Any]) -> _Message | None:
    """The sender and the text of a message another conversation sent, when a system step
    holds one: a subagent's brief, or what a subagent told the conversation that started it.
    """
    content = _str(step.get("content")) or ""
    start, end = content.find(_SYSTEM_OPEN), content.rfind(_SYSTEM_CLOSE)
    if start < 0 or end < start:
        return None
    match = _MESSAGE_RE.fullmatch(content[start + len(_SYSTEM_OPEN) : end].strip())
    return _Message(match.group(1), match.group(2).strip()) if match is not None else None


def _system_blocks(
    step: dict[str, Any], message: _Message | None, parent: str | None
) -> list[RawBlock]:
    """A message from the conversation's parent is its task; one from any other conversation
    is an agent's message. Any other system step is a note of Antigravity's."""
    if message is None:
        text = _str(step.get("content"))
        return [RawBlock(kind=KIND_INJECTED, text=text)] if text else []
    if not message.text:
        return []
    if message.sender == parent:
        return [RawBlock(kind=KIND_TASK, text=message.text)]
    return [RawBlock(kind=KIND_AGENT_MESSAGE, text=f"from {message.sender}\n{message.text}")]


def _planner_blocks(
    step: dict[str, Any], seq: int, compact: bool
) -> tuple[list[RawBlock], list[_Call]]:
    """The blocks of a model step, and its tool calls."""
    blocks: list[RawBlock] = []
    thinking = _str(step.get("thinking"))
    if thinking and thinking.strip():
        blocks.append(RawBlock(kind=KIND_THINKING, text=thinking))
    answer = _str(step.get("content"))
    if answer and answer.strip():
        blocks.append(RawBlock(kind=KIND_ANSWER, text=answer))
    calls: list[_Call] = []
    tool_calls = step.get("tool_calls")
    for index, call in enumerate(tool_calls if isinstance(tool_calls, list) else []):
        # The transcript gives a call no id. The line and the place in it are one.
        call_id = f"{seq}:{index}"
        if not isinstance(call, dict):
            calls.append(_Call(call_id, None))  # keeps the place of the calls after it
            continue
        block = _tool_call_block(call, call_id, compact)
        blocks.append(block)
        calls.append(_Call(call_id, block.tool))
    return blocks, calls


def _tool_call_block(call: dict[str, Any], call_id: str, compact: bool) -> RawBlock:
    name = _str(call.get("name"))
    args = call.get("args")
    tool_input: dict[str, Any] = args if isinstance(args, dict) else {}
    if compact:
        # The compact transcript writes each argument as a JSON text.
        tool_input = {key: _argument(value) for key, value in tool_input.items()}
    if name == _MCP_TOOL:
        server, tool = tool_input.get("ServerName"), tool_input.get("ToolName")
        if isinstance(server, str) and server and isinstance(tool, str) and tool:
            # The name Antigravity gives a tool of an MCP server that it declares.
            name = f"mcp_{server}_{tool}"
            arguments = tool_input.get("Arguments")
            tool_input = arguments if isinstance(arguments, dict) else {"Arguments": arguments}
    command = tool_input.get("CommandLine")
    shell_command = command if name == _SHELL_TOOL and isinstance(command, str) else None
    return RawBlock(
        kind=KIND_TOOL_CALL,
        text=shell_command if shell_command is not None else _compact_json(tool_input),
        tool=name,
        tool_call_id=call_id,
        tool_input=tool_input,
        shell_command=shell_command,
        file_ops=_file_ops(name, tool_input),
    )


def _argument(value: object) -> object:
    """An argument of the compact transcript as a value: ``"\\"a.py\\""`` is ``a.py``. A
    text that is not JSON (one that was cut, for example) stays as it is."""
    if not isinstance(value, str):
        return value
    parsed = parse_json(value)
    return value if parsed is None else parsed


def _file_ops(name: str | None, tool_input: dict[str, Any]) -> list[tuple[str, str]] | None:
    """The file a built-in file tool read or changed. None for any other tool."""
    op = _FILE_TOOL_OPS.get(name or "")
    if op is None:
        return None
    for key in _PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return [(value, op)]
    return []


def _call_of(
    calls: list[_Call], planner_index: object, step_index: object, n_results: int
) -> _Call | None:
    """The call a result answers: Antigravity logs the results of a model step after it,
    in the order of the calls, so the result at index ``i`` answers call ``i - p - 1`` of
    the step at ``p``. A call that was not valid is logged ahead of the others, which is
    why the index decides where the transcript has one, and the order where it has none.
    """
    index = n_results
    if isinstance(planner_index, int) and isinstance(step_index, int):
        index = step_index - planner_index - 1
    return calls[index] if 0 <= index < len(calls) else None


def _result_block(step: dict[str, Any], call: _Call | None) -> RawBlock:
    # The result of a shell command has the command's exit code; a command that failed is
    # a step that is done.
    exit_code = step.get("exit_code")
    failed = isinstance(exit_code, int) and exit_code != 0
    return RawBlock(
        kind=KIND_TOOL_RESULT,
        text=_str(step.get("content")) or "",
        tool=call.tool if call is not None else None,
        tool_call_id=call.id if call is not None else None,
        is_error=failed or _enum(step.get("status"), _STATUS_PREFIX) in _FAILED_STATUSES,
    )


# --- the side file -------------------------------------------------------------------------


@dataclass(frozen=True)
class _Summary:
    """What Antigravity's list of conversations says of one conversation."""

    title: str | None = None
    cwd: str | None = None
    parent: str | None = None
    agent_name: str | None = None


def _summary(rel_path: PurePath, path: Path | None, session_id: str) -> _Summary:
    """The conversation's row of ``conversation_summaries.db``; empty when the path is not
    known, or the database or the row is not there or cannot be read."""
    if path is None or len(path.parts) <= len(rel_path.parts):
        return _Summary()
    db = path.parents[len(rel_path.parts) - 1] / _SUMMARIES
    if not db.is_file():
        return _Summary()
    try:
        row = _summary_row(db, session_id)
    except sqlite3.Error:
        return _Summary()  # locked, or a schema of another version
    if row is None:
        return _Summary()
    parent = _column(row, "parent_conversation_id")
    return _Summary(
        title=_column(row, "title"),
        cwd=_first_folder(_column(row, "workspace_uris")),
        parent=parent if parent != session_id else None,
        agent_name=_column(row, "agent_name"),
    )


def _summary_row(db: Path, session_id: str) -> sqlite3.Row | None:
    try:
        conn = open_database(db)
        try:
            return _select_summary(conn, session_id)
        finally:
            conn.close()
    except sqlite3.OperationalError:
        # A database in WAL mode cannot be opened where its folder cannot be written (a
        # read-only mount). Read the file as it is, without what its log holds.
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?immutable=1", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            return _select_summary(conn, session_id)
        finally:
            conn.close()


def _select_summary(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM conversation_summaries WHERE conversation_id = ?", (session_id,)
    ).fetchone()
    return row


def _column(row: sqlite3.Row, name: str) -> str | None:
    return _str(row[name]) if name in row.keys() else None  # noqa: SIM118 - a Row, not a dict


def _first_folder(workspace_uris: str | None) -> str | None:
    """The first folder of a JSON list of ``file://`` URIs: the conversation's workspace."""
    uris = parse_json(workspace_uris) if workspace_uris else None
    for uri in uris if isinstance(uris, list) else []:
        if isinstance(uri, str) and uri.startswith("file://"):
            folder = unquote(urlparse(uri).path)
            if folder:
                return folder
    return None


# --- values --------------------------------------------------------------------------------


def _enum(value: object, prefix: str) -> str | None:
    """An enum name without the prefix of its protobuf enum."""
    return value.removeprefix(prefix) if isinstance(value, str) else None


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
