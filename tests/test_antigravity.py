"""Antigravity: which files are sessions, what a transcript parses to, and the integration."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path, PurePath
from typing import Any

import pytest

from cocomem import discovery, doctor, ingest, settings
from cocomem.adapters import adapter_for, antigravity, read_session_text
from cocomem.adapters.antigravity import AntigravityAdapter
from cocomem.integrations import IntegrationError, _files, gemini_cli, target_of
from cocomem.integrations import antigravity as integration
from cocomem.integrations.claude_code import skill_text
from cocomem.model import STARTED_BY_AGENT, STARTED_BY_USER, RawSession
from cocomem.normalize import ECHO_PLACEHOLDER
from cocomem.paths import Paths
from cocomem.settings import ExcludeSpec, Settings, Source, SourceSpec
from test_pipeline import Runner

MAIN = "aaaaaaaa-1111-4222-8333-444444444444"
SUB = "bbbbbbbb-1111-4222-8333-444444444444"
CWD = "/home/dev/src/my widgets"
MODEL = "gemini-4-hydrogen-high"
METADATA = (
    "<ADDITIONAL_METADATA>\nThe current local time is: 2026-01-02T10:00:00-08:00.\n"
    "</ADDITIONAL_METADATA>"
)
# The table of Antigravity 2.41, without the columns cocomem does not read.
SUMMARIES_SQL = (
    "CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY, "
    'title text NOT NULL DEFAULT "", step_count integer NOT NULL DEFAULT 0, '
    'workspace_uris text NOT NULL, agent_name text NOT NULL DEFAULT "", '
    'parent_conversation_id text NOT NULL DEFAULT "")'
)

adapter = AntigravityAdapter()


def rel_of(conversation: str, name: str = "transcript_full.jsonl") -> PurePath:
    return PurePath(f"brain/{conversation}/.system_generated/logs/{name}")


def user(index: int, text: str, *, source: str = "USER_EXPLICIT", after: str = METADATA) -> Any:
    return {
        "step_index": index,
        "source": source,
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": f"2026-01-02T10:00:{index:02d}Z",
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n{after}",
    }


def planner(
    index: int, text: str = "", *calls: tuple[str, dict[str, Any]], thinking: str = ""
) -> Any:
    step: dict[str, Any] = {
        "step_index": index,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": f"2026-01-02T10:00:{index:02d}Z",
        "content": text,
        "model": MODEL,
        "input_tokens": 10,
        "output_tokens": 5,
    }
    if thinking:
        step["thinking"] = thinking
    if calls:
        step["tool_calls"] = [{"name": name, "args": args} for name, args in calls]
    return step


def result(index: int, text: str, status: str = "DONE", exit_code: int | None = None) -> Any:
    step = {
        "step_index": index,
        "source": "MODEL",
        "type": "GENERIC",
        "status": status,
        "created_at": f"2026-01-02T10:00:{index:02d}Z",
        "content": text,
    }
    if exit_code is not None:
        step["exit_code"] = exit_code  # only the result of a shell command has one
    return step


def compact_form(step: dict[str, Any]) -> dict[str, Any]:
    """A step as ``transcript.jsonl`` has it: arguments as JSON texts, a long text cut."""
    step = dict(step)
    if "tool_calls" in step:
        step["tool_calls"] = [
            {"name": c["name"], "args": {k: json.dumps(v) for k, v in c["args"].items()}}
            for c in step["tool_calls"]
        ]
    if len(step["content"]) > 40:
        step["content"] = step["content"][:40] + " ...[truncated]"
        step["truncated_fields"] = ["content"]
    return step


def jsonl(steps: list[Any]) -> bytes:
    return b"".join(json.dumps(s).encode() + b"\n" for s in steps)


class Folder:
    """An Antigravity data folder, ``<home>/.gemini/antigravity``."""

    def __init__(self, home: Path) -> None:
        self.root = home / ".gemini" / "antigravity"
        (self.root / "brain").mkdir(parents=True)
        self.db = self.root / "conversation_summaries.db"

    def write(self, conversation: str, steps: list[Any]) -> Path:
        """Both transcripts of a conversation; returns the whole one."""
        logs = self.root / "brain" / conversation / ".system_generated" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "transcript_full.jsonl").write_bytes(jsonl(steps))
        (logs / "transcript.jsonl").write_bytes(jsonl([compact_form(s) for s in steps]))
        return logs / "transcript_full.jsonl"

    def summary(self, conversation: str, **columns: str) -> None:
        conn = sqlite3.connect(self.db)
        conn.execute(SUMMARIES_SQL.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS"))
        row = {
            "conversation_id": conversation,
            "workspace_uris": json.dumps([Path(CWD).as_uri()]),
            **columns,
        }
        conn.execute(
            f"INSERT OR REPLACE INTO conversation_summaries ({', '.join(row)}) "
            f"VALUES ({', '.join('?' * len(row))})",
            list(row.values()),
        )
        conn.commit()
        conn.close()

    def parse(self, conversation: str, name: str = "transcript_full.jsonl") -> RawSession:
        rel = rel_of(conversation, name)
        path = self.root / rel
        return adapter.parse(rel, path.read_bytes(), path)

    def source(self) -> SourceSpec:
        return SourceSpec(name="antigravity", agent="antigravity", root=str(self.root))


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Folder:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return Folder(tmp_path)


def main_steps() -> list[Any]:
    return [
        user(0, "Why does the widget build fail?"),
        planner(
            1,
            "",
            ("run_command", {"CommandLine": "make build", "WaitMsBeforeAsync": 500}),
            ("read_file", {"Path": f"{CWD}/src/widget.c", "StartLine": 1, "EndLine": 40}),
            thinking="Build it, then read the source.",
        ),
        # A command that failed is a step that is done, with the command's exit code.
        result(2, "Created At: 2026-01-02T10:00:02Z\nmake: *** [widget.o] Error 1", exit_code=2),
        result(3, "Created At: 2026-01-02T10:00:03Z\n1: #include <widget.h> and the rest of it"),
        planner(
            4,
            "",
            ("write_file", {"Path": "src/widget.h", "Content": "#pragma once\n"}),
            ("edit_file", {"Path": f"{CWD}/Makefile", "Target": "cc", "Replacement": "clang"}),
        ),
        result(5, "Wrote src/widget.h"),
        result(6, "Target not found", "ERROR"),
        planner(7, "The header was missing; I added it."),
        user(8, "Thanks, ship it"),
        planner(9, "Shipped."),
    ]


# --- files ---------------------------------------------------------------------------------


def test_registry_and_default_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert isinstance(adapter_for("antigravity"), AntigravityAdapter)
    assert adapter.default_roots() == []
    home = tmp_path / ".gemini"
    (home / "antigravity" / "brain").mkdir(parents=True)
    (home / "antigravity-cli" / "brain").mkdir(parents=True)
    (home / "antigravity-ide").mkdir()  # no conversations in it
    assert adapter.default_roots() == [home / "antigravity", home / "antigravity-cli"]
    assert [found.name for found in discovery.discover() if found.agent == "antigravity"] == [
        "antigravity",
        "antigravity-cli",
    ]
    assert integration.folder_for_root(home / "antigravity-cli") == home
    assert target_of("antigravity", str(home / "antigravity")).folder == home


def test_session_files_and_preference(folder: Folder) -> None:
    sid = adapter.session_id
    full, compact = rel_of(MAIN), rel_of(MAIN, "transcript.jsonl")
    assert sid(full) == sid(compact) == MAIN
    for not_a_session in (
        f"brain/{MAIN}/.system_generated/logs/chunks/transcript/00000000.jsonl",
        f"brain/{MAIN}/.system_generated/logs/notes.jsonl",
        f"brain/{MAIN}/scratch/transcript.jsonl",
        f"brain/{MAIN}/task.md",
        f"conversations/{MAIN}.db",
        "conversation_summaries.db",
    ):
        assert sid(PurePath(not_a_session)) is None, not_a_session
    for walked in ("", "brain", f"brain/{MAIN}", f"brain/{MAIN}/.system_generated"):
        assert adapter.is_dir_included(PurePath(walked)), walked
    assert adapter.is_dir_included(full.parent)
    for skipped in (
        "conversations",
        "builtin",
        f"brain/{MAIN}/scratch",
        f"brain/{MAIN}/.user_uploaded",
        f"brain/{MAIN}/.system_generated/tasks",
        f"brain/{MAIN}/.system_generated/logs/chunks",
    ):
        assert not adapter.is_dir_included(PurePath(skipped)), skipped
    assert sorted([compact, full], key=adapter.preference) == [full, compact]

    folder.write(MAIN, main_steps())
    found = dict(discovery.iter_session_files(adapter, folder.root))
    assert found == {full: MAIN, compact: MAIN}
    assert discovery.sessions_with_several_files(folder.source()) == {
        MAIN: sorted([full.as_posix(), compact.as_posix()])
    }


# --- a transcript --------------------------------------------------------------------------


def test_parse_a_main_session(folder: Folder) -> None:
    folder.write(MAIN, main_steps())
    folder.summary(MAIN, title="Fix the widget build")
    raw = folder.parse(MAIN)
    assert raw.session_id == MAIN and raw.parent_session_id is None
    assert raw.title == "Fix the widget build" and raw.cwd == CWD
    assert raw.model == MODEL and raw.started_by == STARTED_BY_USER
    assert (raw.n_records, raw.n_unknown_records, raw.n_bad_lines) == (10, 0, 0)
    assert [(r.seq, [b.kind for b in r.blocks]) for r in raw.records] == [
        (0, ["prompt", "injected"]),
        (1, ["thinking", "tool_call", "tool_call"]),
        (2, ["tool_result"]),
        (3, ["tool_result"]),
        (4, ["tool_call", "tool_call"]),
        (5, ["tool_result"]),
        (6, ["tool_result"]),
        (7, ["answer"]),
        (8, ["prompt", "injected"]),
        (9, ["answer"]),
    ]
    assert raw.records[0].ts == "2026-01-02T10:00:00Z"
    prompt, injected = raw.records[0].blocks
    assert prompt.text == "Why does the widget build fail?"
    assert injected.text == METADATA  # what Antigravity sent with it

    command, read = raw.records[1].blocks[1:]
    assert (command.tool, command.shell_command, command.text) == (
        "run_command",
        "make build",
        "make build",
    )
    assert read.file_ops == [(f"{CWD}/src/widget.c", "read")] and read.shell_command is None
    write, edit = raw.records[4].blocks
    assert write.file_ops == [("src/widget.h", "write")]
    assert edit.file_ops == [(f"{CWD}/Makefile", "edit")]
    # A result has neither an id nor a tool of its own; its place gives both.
    results = [r.blocks[0] for r in raw.records if r.blocks[0].kind == "tool_result"]
    assert [(b.tool, b.tool_call_id, b.is_error) for b in results] == [
        ("run_command", command.tool_call_id, True),
        ("read_file", read.tool_call_id, False),
        ("write_file", write.tool_call_id, False),
        ("edit_file", edit.tool_call_id, True),
    ]
    assert len({command.tool_call_id, read.tool_call_id, write.tool_call_id}) == 3


def test_the_compact_transcript_gives_the_same_calls(folder: Folder) -> None:
    folder.write(MAIN, main_steps())
    folder.summary(MAIN)
    full, compact = folder.parse(MAIN), folder.parse(MAIN, "transcript.jsonl")
    calls = [
        [(b.tool, b.tool_input, b.shell_command, b.file_ops) for b in r.blocks if b.tool_input]
        for r in full.records
    ]
    assert calls == [
        [(b.tool, b.tool_input, b.shell_command, b.file_ops) for b in r.blocks if b.tool_input]
        for r in compact.records
    ]
    assert compact.records[1].blocks[2].tool_input == {
        "Path": f"{CWD}/src/widget.c",
        "StartLine": 1,
        "EndLine": 40,
    }
    # The same lines in both, so the same seq; only the long texts differ.
    assert [r.seq for r in full.records] == [r.seq for r in compact.records]
    assert compact.records[3].blocks[0].text.endswith("...[truncated]")
    assert full.records[3].blocks[0].text.endswith("the rest of it")


def test_rows_of_a_main_session(folder: Folder) -> None:
    path = folder.write(MAIN, main_steps())
    folder.summary(MAIN, title="Fix the widget build")
    rows = ingest.session_rows(
        rel_of(MAIN), path, path.read_bytes(), folder.source(), ExcludeSpec()
    )
    assert rows is not None
    assert rows.session.agent == "antigravity" and rows.session.n_prompts == 2
    assert rows.session.started_at == "2026-01-02T10:00:00.000Z"
    assert rows.session.raw_path == str(path)
    assert [t.prompt for t in rows.turns] == ["Why does the widget build fail?", "Thanks, ship it"]
    assert [(c.command, c.program, c.ok) for c in rows.commands] == [("make build", "make", 0)]
    # A path the agent gave relative to the workspace is one of its files too.
    assert {(t.abs_path, t.path, t.op, t.ok) for t in rows.file_touches} == {
        (f"{CWD}/src/widget.c", "src/widget.c", "read", 1),
        (f"{CWD}/src/widget.h", "src/widget.h", "write", 1),
        (f"{CWD}/Makefile", "Makefile", "edit", 0),
    }
    answered = {(e.seq, e.call_seq, e.call_block) for e in rows.events if e.kind == "tool_result"}
    assert answered == {(2, 1, 1), (3, 1, 2), (5, 4, 0), (6, 4, 1)}
    assert read_session_text("antigravity", rows.session.raw_path) == path.read_bytes()


def test_a_result_finds_its_call_by_its_index_then_by_its_order(folder: Folder) -> None:
    calls: tuple[tuple[str, dict[str, Any]], ...] = (
        ("read_file", {"Path": "a.py"}),
        ("no_such_tool", {}),
        ("read_file", {"Path": "c.py"}),
    )
    # Antigravity logs a call that is not valid ahead of the others.
    folder.write(MAIN, [user(0, "go"), planner(1, "", *calls), result(3, "bad", "INVALID")])
    tools = [(b.tool, b.is_error) for r in folder.parse(MAIN).records[2:] for b in r.blocks]
    assert tools == [("no_such_tool", True)]

    steps = [user(0, "go"), planner(1, "", *calls), result(2, "a"), result(3, "b"), result(9, "x")]
    for step in steps[2:4]:
        del step["step_index"]  # a transcript with no index: the order decides
    folder.write(MAIN, steps)
    raw = folder.parse(MAIN)
    assert [r.blocks[0].tool for r in raw.records[2:]] == ["read_file", "no_such_tool", None]
    # A result that no call of the last model step can own stays, with no call.
    assert raw.records[4].blocks[0].tool_call_id is None


def test_mcp_calls_and_cocomem_output(folder: Folder) -> None:
    steps = [
        user(0, "what did we decide?"),
        planner(
            1,
            "",
            (
                "call_mcp_tool",
                {"ServerName": "cocomem", "ToolName": "search", "Arguments": {"query": "decide"}},
            ),
            ("mcp_cocomem_read", {"session": "s1"}),
            ("call_mcp_tool", {"ServerName": "github", "ToolName": "get_issue", "Arguments": "7"}),
        ),
        result(2, "older session text"),
        result(3, "more older session text"),
        result(4, "issue seven"),
    ]
    path = folder.write(MAIN, steps)
    calls = folder.parse(MAIN).records[1].blocks
    assert [(b.tool, b.tool_input) for b in calls] == [
        ("mcp_cocomem_search", {"query": "decide"}),
        ("mcp_cocomem_read", {"session": "s1"}),
        ("mcp_github_get_issue", {"Arguments": "7"}),
    ]
    rows = ingest.session_rows(
        rel_of(MAIN), path, path.read_bytes(), folder.source(), ExcludeSpec()
    )
    assert rows is not None
    # cocomem's own output is not stored again.
    assert [e.text for e in rows.events if e.kind == "tool_result"] == [
        ECHO_PLACEHOLDER,
        ECHO_PLACEHOLDER,
        "issue seven",
    ]


def system_message(index: int, sender: str, text: str) -> Any:
    """A message one conversation sent to another, as the receiver's transcript has it."""
    return {
        "step_index": index,
        "source": "SYSTEM",
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "created_at": f"2026-01-02T10:00:{index:02d}Z",
        "content": "The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is "
        "provided by the system as important information to pay attention to.\n"
        "<SYSTEM_MESSAGE>\n"
        f"[Message] timestamp=2026-01-02T10:00:{index:02d}Z sender={sender} "
        f"priority=MESSAGE_PRIORITY_HIGH content={text}\n</SYSTEM_MESSAGE>",
    }


def sub_steps() -> list[Any]:
    return [
        system_message(0, MAIN, "Review the header.\nSay what is wrong."),
        planner(1, "", ("read_file", {"Path": "src/widget.h"})),
        result(2, "1: #pragma once"),
        planner(3, "", ("send_message", {"Recipient": MAIN, "Message": "It is fine."})),
        result(4, f'Message sent to "{MAIN}".'),
        planner(5, "Done."),
        system_message(6, MAIN, "Also check the Makefile"),
        system_message(7, "cccccccc-1111-4222-8333-444444444444", "I am done too"),
    ]


def test_a_conversation_another_one_started(folder: Folder) -> None:
    """Its brief is the first step, a message from the conversation that started it."""
    path = folder.write(SUB, sub_steps())
    folder.summary(SUB, parent_conversation_id=MAIN, agent_name="research")
    raw = folder.parse(SUB)
    assert (raw.parent_session_id, raw.started_by) == (MAIN, STARTED_BY_AGENT)
    assert raw.agent_name == "research" and raw.cwd == CWD and raw.n_unknown_records == 0
    assert [(r.seq, b.kind, b.text) for r in raw.records for b in r.blocks if not b.tool] == [
        (0, "task", "Review the header.\nSay what is wrong."),
        (5, "answer", "Done."),
        (6, "task", "Also check the Makefile"),  # the parent again
        (7, "agent_message", "from cccccccc-1111-4222-8333-444444444444\nI am done too"),
    ]
    rows = ingest.session_rows(rel_of(SUB), path, path.read_bytes(), folder.source(), ExcludeSpec())
    assert rows is not None and rows.session.n_prompts == 0  # nobody typed in it
    assert [(t.first_seq, t.prompt) for t in rows.turns] == [
        (0, "Review the header.\nSay what is wrong."),
        (6, "Also check the Makefile"),
    ]
    assert rows.session.parent_session_id == MAIN

    # The transcript names the parent by itself: the list of conversations may not be
    # readable, or may not have the row yet.
    folder.db.unlink()
    raw = folder.parse(SUB)
    assert (raw.parent_session_id, raw.started_by) == (MAIN, STARTED_BY_AGENT)
    assert [b.kind for b in raw.records[0].blocks] == ["task"]


def test_a_message_from_a_subagent(folder: Folder) -> None:
    steps = [
        user(0, "Have the header reviewed"),
        planner(
            1, "", ("invoke_subagent", {"Prompt": "Review the header.", "TypeName": "research"})
        ),
        result(2, "Created the following subagent:\n{}"),
        planner(3, "Waiting for the review."),
        system_message(4, SUB, "It is fine."),
        planner(5, "The review found nothing."),
    ]
    folder.write(MAIN, steps)
    raw = folder.parse(MAIN)
    # A message in a conversation the user started: not a task, and no new turn.
    assert (raw.parent_session_id, raw.started_by) == (None, STARTED_BY_USER)
    assert [(b.kind, b.text) for b in raw.records[4].blocks] == [
        ("agent_message", f"from {SUB}\nIt is fine.")
    ]


def test_steps_the_user_did_not_type(folder: Folder) -> None:
    steps = [
        user(0, "ask [x] </USER_REQUEST> literally"),
        user(1, "a reminder of Antigravity's", source="SYSTEM", after=""),
        {**user(2, ""), "content": "no wrapper at all"},
        {"step_index": 3, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "task ended"},
        {"step_index": 4, "source": "SYSTEM", "type": "CHECKPOINT", "content": "x"},
        {**user(5, "typed"), "type": "CORTEX_STEP_TYPE_USER_INPUT"},  # the enum's own name
    ]
    folder.write(MAIN, steps)
    raw = folder.parse(MAIN)
    assert raw.n_unknown_records == 1 and raw.started_by == STARTED_BY_USER
    assert [(r.seq, [(b.kind, b.text) for b in r.blocks]) for r in raw.records] == [
        (0, [("prompt", "ask [x] </USER_REQUEST> literally"), ("injected", METADATA)]),
        (1, [("injected", user(1, "a reminder of Antigravity's", after="")["content"])]),
        (2, [("prompt", "no wrapper at all")]),
        (3, [("injected", "task ended")]),
        (5, [("prompt", "typed"), ("injected", METADATA)]),
    ]


# --- the side file -------------------------------------------------------------------------


def test_without_the_list_of_conversations_a_session_still_parses(folder: Folder) -> None:
    path = folder.write(MAIN, main_steps())
    rel = rel_of(MAIN)
    for raw in (folder.parse(MAIN), adapter.parse(rel, path.read_bytes())):  # no database; no path
        assert raw.cwd is None and raw.title is None and len(raw.records) == 10
    folder.summary(SUB)  # a database with no row for it
    assert folder.parse(MAIN).cwd is None
    folder.db.write_bytes(b"not a database")
    assert folder.parse(MAIN).cwd is None
    folder.db.unlink()
    sqlite3.connect(folder.db).execute("CREATE TABLE other (x)").connection.close()
    assert folder.parse(MAIN).cwd is None  # a schema of another version


def test_workspace_folders(folder: Folder) -> None:
    folder.write(MAIN, main_steps())
    for uris, cwd in (
        ('["file:///home/dev/a%20b", "file:///home/dev/c"]', "/home/dev/a b"),
        ('["vscode-remote://ssh/x", "file:///home/dev/c"]', "/home/dev/c"),
        ("[]", None),
        ("not json", None),
        ("", None),
    ):
        folder.summary(MAIN, workspace_uris=uris)
        assert folder.parse(MAIN).cwd == cwd, uris


def test_a_database_that_opens_only_as_it_is(
    folder: Folder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder that cannot be written (a read-only mount) cannot hold the files SQLite
    makes to read a database in WAL mode."""
    folder.write(MAIN, main_steps())
    folder.summary(MAIN, title="Fix the widget build")

    def refuse(db: Path, **_: Any) -> sqlite3.Connection:
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(antigravity, "open_database", refuse)
    raw = folder.parse(MAIN)
    assert (raw.title, raw.cwd) == ("Fix the widget build", CWD)


def test_the_folder_is_never_written(folder: Folder) -> None:
    folder.write(MAIN, main_steps())
    folder.summary(MAIN)
    before = {p: p.read_bytes() for p in folder.root.rglob("*") if p.is_file()}
    folder.parse(MAIN)
    assert {p: p.read_bytes() for p in folder.root.rglob("*") if p.is_file()} == before


def test_odd_content_does_not_raise() -> None:
    rel = rel_of(MAIN)
    odd = [
        {"type": "PLANNER_RESPONSE", "tool_calls": [7, {"name": 3, "args": "x"}, {"args": None}]},
        {"type": "PLANNER_RESPONSE", "content": 5, "thinking": ["x"], "tool_calls": "no"},
        {"type": "GENERIC", "content": None, "step_index": "two", "status": 4},
        {"type": "USER_INPUT", "content": None, "source": "USER_EXPLICIT"},
        {"type": 12},
        {},
    ]
    raw = adapter.parse(rel, jsonl(odd) + b"[1]\nnot json\n")
    assert (raw.n_records, raw.n_unknown_records, raw.n_bad_lines) == (6, 2, 2)
    assert [[(b.kind, b.tool) for b in r.blocks] for r in raw.records] == [
        [("tool_call", None), ("tool_call", None)],
        [("tool_result", None)],
    ]
    assert adapter.parse(rel, b"").records == []
    with pytest.raises(ValueError):
        adapter.parse(PurePath("conversations/x.db"), b"")


# --- the pipeline --------------------------------------------------------------------------


async def test_the_pipeline_follows_a_transcript(cocomem_home: Paths, tmp_path: Path) -> None:
    folder = Folder(tmp_path)
    path = folder.write(MAIN, main_steps())
    folder.summary(MAIN, title="Fix the widget build")
    settings = Settings(sources=[Source(name="agy", agent="antigravity", root=str(folder.root))])
    async with Runner(cocomem_home, settings) as r:
        # One session for the two transcripts, read from the whole one.
        assert r.q("select session_id, title, cwd, n_prompts, raw_path from sessions") == [
            (MAIN, "Fix the widget build", CWD, 2, str(path))
        ]
        assert r.q("select count(*) from events where text like '%the rest of it'")[0][0] == 1
        folder.write(MAIN, [*main_steps(), user(10, "one more zetaword"), planner(11, "ok")])
        await r.until(f"select n_prompts from sessions where session_id = '{MAIN}'", 3)
        assert r.q("select count(*) from events_fts where events_fts match 'zetaword'")[0][0] == 1
        # The whole transcript goes away: the compact one is read in its place.
        path.unlink()
        await r.until("select count(*) from sessions where raw_path like '%/transcript.jsonl'", 1)
        assert r.q("select count(*) from events where text like '%...[truncated]'")[0][0] >= 1


def test_doctor_takes_the_two_transcripts_as_one_session(
    cocomem_home: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = Folder(tmp_path)
    folder.write(MAIN, main_steps())
    source = Source(name="agy", agent="antigravity", root=str(folder.root))
    settings.save_settings(cocomem_home, Settings(sources=[source]))
    monkeypatch.setenv("COCOMEM_NO_DAEMON", "1")
    _ok, report = doctor.run_checks(cocomem_home)
    assert f"source agy: 1 sessions in {folder.root}" in report
    assert "more than one file" not in report
    assert f"no antigravity integration in {tmp_path / '.gemini'}" in report


# --- the integration -----------------------------------------------------------------------


def _mcp(home: Path) -> Any:
    return json.loads((home / "config" / "mcp_config.json").read_text())


def test_install_and_uninstall_leave_antigravitys_files_as_they_were(tmp_path: Path) -> None:
    home = tmp_path / ".gemini"
    (home / "config").mkdir(parents=True)
    (home / "config" / "mcp_config.json").write_bytes(b"")  # as Antigravity makes it
    done = integration.install(home)
    assert any("added the MCP server" in line for line in done)
    assert _mcp(home) == {"mcpServers": {"cocomem": {"command": "cocomem", "args": ["mcp"]}}}
    skill = home / "config" / "skills" / "cocomem" / "SKILL.md"
    assert skill.read_text() == skill_text()
    assert (home / "GEMINI.md").read_text() == _files.MD_SECTION
    assert integration.is_installed(home)
    assert integration.install(home) == []  # a second run does nothing

    done = integration.uninstall(home)
    assert any("removed the MCP server" in line for line in done)
    assert (home / "config" / "mcp_config.json").read_bytes() == b""
    assert not skill.parent.exists() and not (home / "GEMINI.md").exists()
    assert not integration.is_installed(home)
    assert integration.uninstall(home) == []


def test_install_into_a_home_with_no_config(tmp_path: Path) -> None:
    home = tmp_path / ".gemini"
    integration.install(home)
    assert integration.is_installed(home)
    integration.uninstall(home)
    assert not (home / "config" / "mcp_config.json").exists()


def test_install_keeps_the_users_servers_and_rules(tmp_path: Path) -> None:
    home = tmp_path / ".gemini"
    (home / "config").mkdir(parents=True)
    original = json.dumps({"mcpServers": {"other": {"url": "https://x"}}}, indent=4) + "\n"
    (home / "config" / "mcp_config.json").write_text(original)
    (home / "GEMINI.md").write_text("Be brief.\n")
    integration.install(home)
    assert set(_mcp(home)["mcpServers"]) == {"other", "cocomem"}
    assert (home / "GEMINI.md").read_text() == "Be brief.\n\n" + _files.MD_SECTION
    integration.uninstall(home)
    assert (home / "config" / "mcp_config.json").read_text() == original
    assert (home / "GEMINI.md").read_text() == "Be brief.\n"


def test_an_entry_of_the_users_own_is_left_alone(tmp_path: Path) -> None:
    home = tmp_path / ".gemini"
    (home / "config").mkdir(parents=True)
    own = {"mcpServers": {"cocomem": {"command": "/opt/bin/cocomem", "args": ["mcp"]}}}
    (home / "config" / "mcp_config.json").write_text(json.dumps(own))
    assert any("left as it is" in line for line in integration.install(home))
    integration.uninstall(home)
    assert _mcp(home) == own


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", '{"mcpServers": []}'])
def test_a_config_that_cannot_be_read_is_not_changed(tmp_path: Path, text: str) -> None:
    home = tmp_path / ".gemini"
    (home / "config").mkdir(parents=True)
    (home / "config" / "mcp_config.json").write_text(text)
    with pytest.raises(IntegrationError):
        integration.install(home)
    assert (home / "config" / "mcp_config.json").read_text() == text
    assert not (home / "config" / "skills").exists() and not (home / "GEMINI.md").exists()


@pytest.mark.parametrize("first", ["antigravity", "gemini-cli"])
def test_the_rules_section_is_shared_with_gemini_cli(tmp_path: Path, first: str) -> None:
    """Both read ``GEMINI.md`` of the Gemini home: the section is there once, and stays
    until neither is installed."""
    home = tmp_path / ".gemini"
    rules = home / "GEMINI.md"
    integration.install(home)
    gemini_cli.install(home)
    assert rules.read_text() == _files.MD_SECTION
    if first == "antigravity":
        integration.uninstall(home)
        assert rules.read_text() == _files.MD_SECTION and gemini_cli.is_installed(home)
        gemini_cli.uninstall(home)
    else:
        gemini_cli.uninstall(home)
        assert rules.read_text() == _files.MD_SECTION and integration.is_installed(home)
        integration.uninstall(home)
    assert not rules.exists()
