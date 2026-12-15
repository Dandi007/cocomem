"""The two adapters: which files are sessions, and what a file parses to."""

from __future__ import annotations

from pathlib import Path, PurePath

import pytest
import zstandard

from builders import (
    CLAUDE_SESSION_ID,
    CODEX_SESSION_ID,
    FIXTURE_CLAUDE_ROOT,
    FIXTURE_CODEX_ROOT,
    SUBAGENT_ID,
    Record,
    claude_agent_name,
    claude_api_request,
    claude_assistant,
    claude_bash_edit_diff,
    claude_image,
    claude_pr_link,
    claude_record,
    claude_slash_command,
    claude_subagent_path,
    claude_text,
    claude_thinking,
    claude_tool_result,
    claude_tool_use,
    claude_user,
    codex_agent_message,
    codex_command,
    codex_event,
    codex_file_change,
    codex_function_call,
    codex_function_output,
    codex_line,
    codex_message,
    codex_reasoning,
    codex_response_item,
    codex_session_meta,
    codex_turn_context,
    fixture_claude_main,
    fixture_claude_subagent,
    fixture_codex,
    parse_session,
    sample_codex,
    session_rows,
    stable_id,
    to_bytes,
    write_codex_compressed,
    write_fixtures,
)
from cocomem.adapters import adapter_for, all_adapters
from cocomem.adapters.base import DecodeError, iter_lines
from cocomem.adapters.claude_code import ClaudeCodeAdapter
from cocomem.adapters.codex import CodexAdapter
from cocomem.model import RawBlock, RawSession
from cocomem.paths import Paths

PARENT = CLAUDE_SESSION_ID
SUBAGENT_REL = PurePath(claude_subagent_path(Path("root"), SUBAGENT_ID).relative_to("root"))
REMINDER = "<system-reminder>\nThe task list is empty.\n</system-reminder>"


def kinds(raw: RawSession) -> list[tuple[int, str]]:
    return [(record.seq, block.kind) for record in raw.records for block in record.blocks]


def blocks(raw: RawSession) -> list[RawBlock]:
    return [block for record in raw.records for block in record.blocks]


def texts_by_record(raw: RawSession, n_records: int) -> list[list[tuple[str, str]]]:
    """The (kind, text) of the blocks each of the first ``n_records`` lines gives."""
    by_seq = {record.seq: record.blocks for record in raw.records}
    return [[(b.kind, b.text) for b in by_seq.get(seq, [])] for seq in range(n_records)]


# --- fixtures ----------------------------------------------------------------------------


def test_fixture_files_match_builders(tmp_path: Path) -> None:
    """The committed fixture files are what the builders write."""
    write_fixtures(tmp_path / "claude_code", tmp_path / "codex")
    built = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file())
    fixtures = FIXTURE_CLAUDE_ROOT.parent
    committed = sorted(
        p.relative_to(fixtures)
        for root in (FIXTURE_CLAUDE_ROOT, FIXTURE_CODEX_ROOT)
        for p in root.rglob("*")
        if p.is_file()
    )
    assert committed == built
    codex = CodexAdapter()
    for rel in built:
        # Compressed bytes may differ between zstd versions; the content may not.
        expected = codex.decode(PurePath(rel), (tmp_path / rel).read_bytes())
        assert codex.decode(PurePath(rel), (fixtures / rel).read_bytes()) == expected, rel


def test_registry_has_every_agent() -> None:
    assert set(all_adapters()) == {
        "claude-code",
        "codex",
        "gemini-cli",
        "opencode",
        "cursor",
        "antigravity",
    }
    assert isinstance(adapter_for("claude-code"), ClaudeCodeAdapter)
    assert isinstance(adapter_for("codex"), CodexAdapter)


# --- Claude Code: paths ------------------------------------------------------------------


def test_claude_code_session_id_from_path() -> None:
    adapter = ClaudeCodeAdapter()
    assert adapter.session_id(PurePath(f"-home-dev/{PARENT}.jsonl")) == PARENT
    assert (
        adapter.session_id(PurePath(f"-home-dev/{PARENT}/subagents/agent-abc123.jsonl"))
        == f"abc123.{PARENT}"
    )
    assert (
        adapter.session_id(
            PurePath(f"-home-dev/{PARENT}/subagents/workflows/wf-1/agent-ff00.jsonl")
        )
        == f"ff00.{PARENT}"
    )
    # Not session files.
    for path in (
        f"-home-dev/{PARENT}/subagents/agent-abc123.meta.json",
        f"-home-dev/{PARENT}/tool-results/out.jsonl",
        f"-home-dev/{PARENT}/subagents/notes.jsonl",
        "-home-dev/notes.jsonl",
        "-home-dev/sessions-index.json",
        f"{PARENT}.jsonl",
    ):
        assert adapter.session_id(PurePath(path)) is None, path


def test_claude_code_walks_only_session_folders() -> None:
    adapter = ClaudeCodeAdapter()
    assert adapter.is_dir_included(PurePath("-home-dev"))
    assert adapter.is_dir_included(PurePath(f"-home-dev/{PARENT}"))
    assert adapter.is_dir_included(PurePath(f"-home-dev/{PARENT}/subagents"))
    assert adapter.is_dir_included(PurePath(f"-home-dev/{PARENT}/subagents/workflows/wf-1"))
    assert not adapter.is_dir_included(PurePath(f"-home-dev/{PARENT}/tool-results"))


def test_claude_code_decode_is_identity() -> None:
    adapter = ClaudeCodeAdapter()
    path = PurePath(f"-home-dev/{PARENT}.jsonl")
    assert adapter.decode(path, b'{"a": 1}\n') == b'{"a": 1}\n'
    assert adapter.preference(path) == (str(path),)


def test_claude_code_default_roots(
    cocomem_home: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = ClaudeCodeAdapter()
    home = Path.home()
    assert adapter.default_roots() == []

    (home / ".claude" / "projects").mkdir(parents=True)
    (home / ".claude-work" / "projects").mkdir(parents=True)
    (home / ".claude-empty").mkdir()  # a profile with no projects folder
    # A second name for the default profile: listed once, by real path.
    (home / ".claude-link").symlink_to(home / ".claude")
    other = tmp_path / "other-profile"
    (other / "projects").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))

    assert adapter.default_roots() == [
        other / "projects",
        home / ".claude" / "projects",
        home / ".claude-work" / "projects",
    ]

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    assert adapter.default_roots() == [
        home / ".claude" / "projects",
        home / ".claude-work" / "projects",
    ]


# --- Claude Code: parsing ----------------------------------------------------------------


def test_claude_code_subagent_identity() -> None:
    adapter = ClaudeCodeAdapter()
    path = fixture_claude_subagent()
    rel = PurePath(path.relative_to(FIXTURE_CLAUDE_ROOT))
    raw = adapter.parse(rel, path.read_bytes())

    assert raw.session_id == f"{SUBAGENT_ID}.{PARENT}"
    assert raw.parent_session_id == PARENT
    assert raw.agent_name == "caller-finder"
    assert raw.started_by == "agent"
    # User text is the brief a parent agent gave, not something the user typed.
    assert kinds(raw) == [(0, "task"), (2, "tool_call"), (3, "tool_result"), (4, "answer")]
    assert "prompt" not in {kind for _, kind in kinds(raw)}
    # The id comes from the path alone.
    assert adapter.session_id(rel) == raw.session_id


def test_claude_code_main_session_fields() -> None:
    path = fixture_claude_main()
    raw = parse_session(
        "claude-code", path.read_bytes(), PurePath(path.relative_to(FIXTURE_CLAUDE_ROOT))
    )
    assert raw.session_id == PARENT
    assert raw.parent_session_id is None
    assert raw.cwd == "/home/dev/src/widgets"
    assert raw.branch == "main"
    assert raw.model == "claude-test-1"
    assert raw.title == "Retry flake fix"  # the custom title, though an AI title came later
    assert raw.started_by == "user"
    assert raw.repo_url is None
    assert raw.n_records == 28
    assert raw.n_unknown_records == 1
    assert raw.n_bad_lines == 1


def test_claude_code_user_record_kinds_use_the_first_rule_that_applies() -> None:
    records = [
        claude_user("Typed by the user."),
        claude_user("Older record, no origin.", origin=None),
        claude_user("<not-a-wrapper> but a compaction summary", isCompactSummary=True),
        claude_user("Written by the harness.", isMeta=True),
        claude_user("A task finished.", origin="task-notification"),
        claude_user("From a peer agent.", origin="peer"),
        claude_user("From a peer agent, through the harness.", origin="peer", isMeta=True),
        claude_user("Sent by the harness.", origin=None, promptSource="system"),
        claude_user("Looks typed, but the record says otherwise.", promptSource="system"),
        claude_user(f"{REMINDER}\nNot split: the record decides.", isMeta=True),
        claude_user("<system-reminder>be careful</system-reminder>"),
        claude_user("[Request interrupted by user]"),
        claude_user("  \n<local-command-stdout>ok</local-command-stdout>"),
        claude_user("A summary that is also meta.", isCompactSummary=True, isMeta=True),
        claude_user("A summary from a peer.", isCompactSummary=True, origin="peer"),
        claude_user("   "),  # nothing to store
    ]
    raw = parse_session("claude-code", records)
    assert [kind for _, kind in kinds(raw)] == [
        "prompt",
        "prompt",
        "summary",
        "injected",
        "injected",
        "agent_message",
        "agent_message",
        "injected",
        "injected",
        "injected",
        "injected",
        "injected",
        "injected",
        "summary",
        "summary",
    ]


def test_claude_code_harness_text_before_the_prompt_is_split_off() -> None:
    opened = "<ide_opened_file>The user opened src/a.py in the IDE.</ide_opened_file>"
    notification = '<task-notification id="7">\nThe build finished.\n</task-notification>'
    first, second = "[Referenced session: 1f2e — Retry flake]", "[Referenced session: 9a8b]\nmain"
    stdout = "<local-command-stdout>Total cost: 0.12</local-command-stdout>"
    cases: list[tuple[str, list[tuple[str, str]]]] = [
        # Wrappers at the start are one injected block; the rest is what the user typed.
        (f"{REMINDER}\n\nFix the parser.", [("injected", REMINDER), ("prompt", "Fix the parser.")]),
        (
            f"{REMINDER}\n{opened}\n  {notification}Fix it.",
            [("injected", f"{REMINDER}\n{opened}\n  {notification}"), ("prompt", "Fix it.")],
        ),
        (
            f"{first}\n\nContinue that work.",
            [("injected", first), ("prompt", "Continue that work.")],
        ),
        (
            f"{first}\n\n{second}\n \n{REMINDER}\nGo on.\n\nAnd test it.",
            [
                ("injected", f"{first}\n\n{second}\n \n{REMINDER}"),
                ("prompt", "Go on.\n\nAnd test it."),
            ],
        ),
        # Wrappers alone give no prompt.
        (REMINDER, [("injected", REMINDER)]),
        (f"\n{REMINDER}\n{stdout}\n", [("injected", f"{REMINDER}\n{stdout}")]),
        (
            f"{first}\nno blank line ends the header",
            # The header's first line only: the text under it is not lost with it.
            [("injected", first), ("prompt", "no blank line ends the header")],
        ),
        # What follows the wrappers may be a message from another session, or a harness note.
        (
            f"{REMINDER}\n[Message from session: 1f2e]\nThe build is green.",
            [
                ("injected", REMINDER),
                ("agent_message", "[Message from session: 1f2e]\nThe build is green."),
            ],
        ),
        (
            "[Message from session: 1f2e] Done.",
            [("agent_message", "[Message from session: 1f2e] Done.")],
        ),
        (
            f"{REMINDER}[Request interrupted by user for tool use]",
            [("injected", REMINDER), ("injected", "[Request interrupted by user for tool use]")],
        ),
        # A tag or a bracket the harness is not known to write is the user's text.
        ("<div>center this</div> please", [("prompt", "<div>center this</div> please")]),
        ("<system-reminder>never closed", [("prompt", "<system-reminder>never closed")]),
        (
            "<system-reminders>x</system-reminders>",
            [("prompt", "<system-reminders>x</system-reminders>")],
        ),
        ("[Image: shot.png] what is this?", [("prompt", "[Image: shot.png] what is this?")]),
        (
            "[SYSTEM NOTIFICATION] not a known note",
            [("prompt", "[SYSTEM NOTIFICATION] not a known note")],
        ),
        # A wrapper that is not at the start is part of the text.
        (f"Explain this:\n{REMINDER}", [("prompt", f"Explain this:\n{REMINDER}")]),
        (
            f"{REMINDER}\n<b>bold</b>\n{opened}",
            [("injected", REMINDER), ("prompt", f"<b>bold</b>\n{opened}")],
        ),
    ]
    records = [claude_user(text) for text, _ in cases]
    raw = parse_session("claude-code", records)
    assert texts_by_record(raw, len(cases)) == [expected for _, expected in cases]

    # In a subagent transcript, what remains is the task.
    raw = parse_session(
        "claude-code", [claude_user(text, agent_id=SUBAGENT_ID) for text, _ in cases], SUBAGENT_REL
    )
    assert texts_by_record(raw, len(cases)) == [
        [("task" if kind == "prompt" else kind, text) for kind, text in expected]
        for _, expected in cases
    ]

    # A record with several text blocks: each text is split by itself.
    raw = parse_session("claude-code", [claude_user([f"{REMINDER}\nOne.", REMINDER, "Two."])])
    assert texts_by_record(raw, 1) == [
        [("injected", REMINDER), ("prompt", "One."), ("injected", REMINDER), ("prompt", "Two.")]
    ]


def test_claude_code_slash_command_is_a_prompt() -> None:
    stdout = "<local-command-stdout>Total cost: 0.12</local-command-stdout>"
    cases: list[tuple[str, list[tuple[str, str]]]] = [
        (claude_slash_command("land-changes"), [("prompt", "/land-changes")]),
        (claude_slash_command("review-pr", "12"), [("prompt", "/review-pr 12")]),
        (claude_slash_command("compact", ""), [("prompt", "/compact")]),
        # The tags in another order, with white space around the values.
        (
            "<command-message>review-pr</command-message>\n<command-args> 12 --strict\n"
            "</command-args>\n<command-name> /review-pr </command-name>\n",
            [("prompt", "/review-pr 12 --strict")],
        ),
        # Other wrappers in the same text stay harness text.
        (
            f"{REMINDER}\n{claude_slash_command('cost')}\n{stdout}",
            [("injected", f"{REMINDER}\n{stdout}"), ("prompt", "/cost")],
        ),
        # With text after the wrappers, that text is the prompt.
        (
            f"{claude_slash_command('review-pr', '12')}\nAlso check the tests.",
            [
                ("injected", claude_slash_command("review-pr", "12")),
                ("prompt", "Also check the tests."),
            ],
        ),
        # No command name: only wrappers.
        (
            "<command-message>compact</command-message>",
            [("injected", "<command-message>compact</command-message>")],
        ),
        ("<command-name> </command-name>", [("injected", "<command-name> </command-name>")]),
    ]
    raw = parse_session("claude-code", [claude_user(text, origin=None) for text, _ in cases])
    assert texts_by_record(raw, len(cases)) == [expected for _, expected in cases]

    # A command the harness ran is not one the user typed.
    raw = parse_session("claude-code", [claude_user(claude_slash_command("compact"), isMeta=True)])
    assert [kind for _, kind in kinds(raw)] == ["injected"]


def test_claude_code_started_by() -> None:
    def started_by(records: list[Record], rel_path: PurePath | None = None) -> str | None:
        return parse_session("claude-code", records, rel_path).started_by

    wrapper_only = claude_user(REMINDER)
    peer = claude_user("From a peer agent.", origin="peer")
    typed = claude_user("Typed by the user.")
    unsaid = claude_user("Sent through the SDK.", origin=None)

    assert started_by([typed]) == "user"
    assert started_by([claude_user("Typed.", origin=None, promptSource="typed")]) == "user"
    assert started_by([claude_user(claude_slash_command("review-pr", "12"))]) == "user"
    assert started_by([unsaid]) is None
    assert started_by([claude_user("From a script.", origin=None, promptSource="sdk")]) is None
    # Only the first record that gives a prompt counts.
    assert started_by([wrapper_only, peer, claude_assistant("Hello."), typed, unsaid]) == "user"
    assert started_by([wrapper_only, unsaid, typed]) is None
    assert started_by([wrapper_only, peer, claude_assistant("No prompt at all.")]) is None
    assert started_by([]) is None
    # A subagent transcript is started by an agent, whatever its records say.
    in_subagent = claude_user("Typed.", agent_id=SUBAGENT_ID, promptSource="typed")
    assert started_by([in_subagent], SUBAGENT_REL) == "agent"
    assert started_by([], SUBAGENT_REL) == "agent"


def test_claude_code_shell_changes_come_from_the_bash_edit_diff() -> None:
    both = claude_bash_edit_diff(["/repo/a.py", "src/b.py"], ["src/b.py", "/repo/c.py"])
    only_changed = claude_bash_edit_diff([], ["/repo/d.py"])
    two_results = claude_tool_result("t5", "first", bash_edit_diff=only_changed)
    two_results["message"]["content"].append(
        {"type": "tool_result", "tool_use_id": "t6", "content": "second"}
    )
    wrong_types = claude_tool_result("t7", "ok")
    wrong_types["toolUseResult"]["bashEditDiff"] = {
        "files": [{"filePath": 5}, "x", {"filePath": ""}],
        "changedFiles": "all",
    }
    not_an_object = claude_tool_result("t8", "ok")
    not_an_object["toolUseResult"] = "Error: the command failed"
    records = [
        claude_tool_result("t1", "sed ran", bash_edit_diff=both),
        claude_tool_result("t2", "ok", bash_edit_diff=only_changed),
        claude_tool_result("t3", "no diff"),
        claude_tool_result("t4", "nothing changed", bash_edit_diff=claude_bash_edit_diff([])),
        two_results,
        wrong_types,
        not_an_object,
    ]
    got = blocks(parse_session("claude-code", records))
    assert [(b.tool_call_id, b.shell_changes) for b in got] == [
        ("t1", [("/repo/a.py", "edit"), ("src/b.py", "edit"), ("/repo/c.py", "edit")]),
        ("t2", [("/repo/d.py", "edit")]),
        ("t3", None),
        ("t4", None),
        ("t5", [("/repo/d.py", "edit")]),
        ("t6", None),
        ("t7", None),
        ("t8", None),
    ]


def test_claude_code_repeated_pr_link_gives_one_block() -> None:
    records = [
        claude_pr_link("acme/widgets", 42),
        claude_user("Open the next one."),
        claude_pr_link("acme/widgets", 42),
        claude_pr_link("acme/widgets", 43),
        claude_pr_link("acme/widgets", 42),
        claude_pr_link("acme/other", 42),
        claude_pr_link("acme/widgets", 43),
    ]
    raw = parse_session("claude-code", records)
    assert [(seq, b.kind, b.link) for seq, b in _numbered(raw)] == [
        (0, "link", ("pr", "acme/widgets#42")),
        (1, "prompt", None),
        (3, "link", ("pr", "acme/widgets#43")),
        (5, "link", ("pr", "acme/other#42")),
    ]
    assert raw.n_unknown_records == 0


def test_claude_code_api_requests_are_skipped_and_known() -> None:
    answer = claude_assistant("An answer with a distinctive word: quokka.")
    records = [
        claude_user("Say something."),
        answer,
        claude_api_request(answer),
        claude_record("api-request", message=answer["message"]),
        claude_record("api-request-shape", shape={}),
        claude_record("system", subtype="turn_duration"),
        claude_record("file-history-snapshot", snapshot={}),
        claude_record("reduce-session-note", note="known by its prefix"),
        claude_record("summary", summary="an old-style summary record"),
        claude_record("brand-new-type"),
        {"no_type": True},
    ]
    raw = parse_session("claude-code", records)
    assert kinds(raw) == [(0, "prompt"), (1, "answer")]
    assert raw.n_records == 11
    assert raw.n_unknown_records == 2  # the new type and the record with no type
    assert raw.n_bad_lines == 0


def test_claude_code_assistant_blocks() -> None:
    records = [
        claude_assistant(
            [
                claude_thinking(""),  # no visible text: dropped
                claude_thinking("Visible reasoning.", signature="x" * 500),
                "Some answer.",
                claude_tool_use("Bash", {"command": "ls -la", "description": "List"}, id="t1"),
                claude_tool_use("Read", {"file_path": "/repo/a.py", "limit": 10}, id="t2"),
                claude_tool_use(
                    "Edit",
                    {"file_path": "/repo/a.py", "old_string": "old text", "new_string": "new text"},
                    id="t3",
                ),
                claude_tool_use(
                    "Write", {"file_path": "/repo/b.py", "content": "print(1)"}, id="t4"
                ),
                claude_tool_use("mcp__tracker__find", {"query": "naïve café", "limit": 5}, id="t5"),
            ]
        )
    ]
    raw = parse_session("claude-code", records)
    got = blocks(raw)
    assert [b.kind for b in got] == ["thinking", "answer"] + ["tool_call"] * 5
    assert got[0].text == "Visible reasoning."
    assert [b.tool for b in got[2:]] == ["Bash", "Read", "Edit", "Write", "mcp__tracker__find"]
    assert [b.tool_call_id for b in got[2:]] == ["t1", "t2", "t3", "t4", "t5"]
    assert [b.text for b in got[2:]] == [
        "ls -la",
        "/repo/a.py",
        "/repo/a.py\nnew text",
        "/repo/b.py\nprint(1)",
        '{"query":"naïve café","limit":5}',
    ]
    assert got[2].tool_input == {"command": "ls -la", "description": "List"}


def test_claude_code_tool_result_content_forms() -> None:
    records = [
        claude_tool_result("t1", "plain text"),
        claude_tool_result("t2", ["first part", claude_image(), claude_text("second part")], True),
        claude_tool_result("t3", [claude_image()]),
        claude_user(["Look at this picture.", claude_image()]),
    ]
    raw = parse_session("claude-code", records)
    got = blocks(raw)
    assert [(b.kind, b.text, b.tool_call_id, b.is_error) for b in got] == [
        ("tool_result", "plain text", "t1", False),  # is_error absent means false
        ("tool_result", "first part\nsecond part", "t2", True),
        ("tool_result", "", "t3", False),
        ("prompt", "Look at this picture.", None, False),
    ]


def test_claude_code_metadata_comes_from_the_first_record_that_has_it() -> None:
    records = [
        claude_record("system", subtype="informational"),
        claude_assistant("Synthetic.", model="<synthetic>", cwd="/first/cwd", branch="first"),
        claude_assistant("Real.", model="model-a", cwd="/second/cwd", branch="second"),
        claude_assistant("Later.", model="model-b"),
        claude_agent_name("first-name"),
        claude_agent_name("last-name"),
    ]
    raw = parse_session("claude-code", records)
    assert (raw.cwd, raw.branch, raw.model) == ("/first/cwd", "first", "model-a")
    assert raw.agent_name == "last-name"
    assert raw.title is None


def test_half_written_last_line() -> None:
    complete = to_bytes([claude_user("First prompt."), claude_assistant("First answer.")])
    last = to_bytes([claude_assistant("An answer with a snowman ☃ in it.")])

    # A last line with no newline is a record still being written.
    cut = last[: len(last) // 2]
    raw = parse_session("claude-code", complete + cut)
    assert kinds(raw) == [(0, "prompt"), (1, "answer")]
    assert (raw.n_records, raw.n_bad_lines) == (2, 0)

    # The same when the write stopped in the middle of a multi-byte character.
    middle = last.index("☃".encode()) + 1
    raw = parse_session("claude-code", complete + last[:middle])
    assert kinds(raw) == [(0, "prompt"), (1, "answer")]
    assert (raw.n_records, raw.n_bad_lines) == (2, 0)

    # Once the line is complete, the record appears with the next line number.
    raw = parse_session("claude-code", complete + last)
    assert kinds(raw) == [(0, "prompt"), (1, "answer"), (2, "answer")]
    assert blocks(raw)[2].text == "An answer with a snowman ☃ in it."
    assert (raw.n_records, raw.n_bad_lines) == (3, 0)

    # A file with no complete line yet holds nothing.
    raw = parse_session("claude-code", cut)
    assert (raw.records, raw.n_records, raw.n_bad_lines) == ([], 0, 0)


def test_bad_and_blank_lines_keep_line_numbers() -> None:
    records = [claude_user("One."), "not json", "", "[1, 2]", '"text"', claude_assistant("Two.")]
    raw = parse_session("claude-code", records)
    assert kinds(raw) == [(0, "prompt"), (5, "answer")]
    assert raw.n_records == 2
    assert raw.n_bad_lines == 3  # the blank line is not a bad line


def test_line_nested_too_deeply_is_a_bad_line() -> None:
    depth = 200_000
    nested = '{"type": "user", "message": ' + "[" * depth + "]" * depth + "}"
    raw = parse_session("claude-code", [claude_user("One."), nested, claude_assistant("Two.")])
    assert kinds(raw) == [(0, "prompt"), (2, "answer")]
    assert (raw.n_records, raw.n_bad_lines) == (2, 1)

    # The same for JSON inside a JSON string, which Codex parses a second time.
    call = codex_function_call("shell", "[" * depth + "]" * depth, "c1")
    got = blocks(parse_session("codex", [call]))
    assert [(b.kind, b.tool, len(b.text)) for b in got] == [("tool_call", "shell", 2 * depth)]


def test_lone_surrogate_escapes_are_replaced() -> None:
    lines = [
        '{"a": "x\\ud83dy", "b": ["\\ude00", {"\\udc00k": "\\uD83D\\uDE00"}], "n": 1}',
        '{"a": "no escape here"}',
        '{"a": "an escaped backslash: \\\\ud83d"}',
    ]
    objs = [line.obj for line in iter_lines(("\n".join(lines) + "\n").encode())]
    assert objs == [
        {"a": "x\ufffdy", "b": ["\ufffd", {"\ufffdk": "\U0001f600"}], "n": 1},
        {"a": "no escape here"},
        {"a": "an escaped backslash: \\ud83d"},
    ]


def test_claude_code_wrong_typed_fields_do_not_raise() -> None:
    records: list[Record | str] = [
        {"type": ["user"]},
        {"type": {"name": "user"}},
        {"type": 7},
        {"type": "user", "message": "a string, not an object"},
        {"type": "user", "message": {"content": 12}},
        {"type": "user", "message": {"content": {"type": "text", "text": "an object"}}},
        {"type": "user", "message": {"content": [7, "bare", None, {"type": ["text"]}]}},
        {"type": "user", "message": {"content": [{"type": "text", "text": 5}]}},
        {
            "type": "user",
            "origin": "human",
            "isMeta": "yes",
            "timestamp": 1767348000,
            "cwd": ["/repo"],
            "gitBranch": {"name": "main"},
            "message": {"content": [{"type": "text", "text": "Kept: the text is a string."}]},
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": 9, "content": 4, "is_error": "no"},
                    {"type": "tool_result", "tool_use_id": ["x"], "content": [3, {"type": "text"}]},
                ]
            },
        },
        {"type": "assistant", "message": {"model": 4, "content": "A string answer."}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "thinking", "thinking": ["not text"]},
                    {"type": "tool_use", "id": 3, "name": ["Bash"], "input": "ls"},
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": ["ls"]}},
                    {"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": 5}},
                    {"type": "tool_use", "id": "t3", "name": "MultiEdit", "input": {"edits": "x"}},
                    {
                        "type": "tool_use",
                        "id": "t4",
                        "name": "MultiEdit",
                        "input": {"file_path": "/a.py", "edits": [3, {"new_string": 4}]},
                    },
                ]
            },
        },
        {"type": "custom-title", "customTitle": ["a", "list"]},
        {"type": "ai-title", "aiTitle": 3},
        {"type": "agent-name", "agentName": {"first": "x"}},
        {"type": "pr-link", "prNumber": "12", "prUrl": 5, "prRepository": ["acme/widgets"]},
        {"type": "pr-link", "prNumber": [1], "prUrl": "https://example.com/not-a-pull-request"},
    ]
    raw = parse_session("claude-code", records)
    assert raw.n_records == len(records)
    assert raw.n_bad_lines == 0
    assert raw.n_unknown_records == 3
    assert (raw.cwd, raw.branch, raw.model, raw.title, raw.agent_name) == (None,) * 5
    assert [(seq, b.kind, b.tool, b.text) for seq, b in _numbered(raw)] == [
        (8, "injected", None, "Kept: the text is a string."),  # isMeta is set, whatever it is
        (9, "tool_result", None, ""),
        (9, "tool_result", None, ""),
        (10, "answer", None, "A string answer."),
        (11, "tool_call", None, "{}"),
        (11, "tool_call", "Bash", '{"command":["ls"]}'),
        (11, "tool_call", "Read", '{"file_path":5}'),
        (11, "tool_call", "MultiEdit", '{"edits":"x"}'),
        (11, "tool_call", "MultiEdit", "/a.py"),
    ]
    assert raw.records[0].ts is None
    # The rows can be built from it too.
    rows = session_rows("claude-code", records)
    assert rows.session.n_events == 9
    assert (rows.commands, rows.links) == ([], [])
    assert [(f.abs_path, f.op) for f in rows.file_touches] == [("/a.py", "edit")]


def test_codex_wrong_typed_fields_do_not_raise() -> None:
    def item(**payload: object) -> Record:
        return {"timestamp": 5, "type": "response_item", "payload": payload}

    def event(**payload: object) -> Record:
        return {"timestamp": ["now"], "type": "event_msg", "payload": payload}

    records: list[Record | str] = [
        {"type": ["session_meta"], "payload": {}},
        {"type": {"a": 1}},
        {"type": "session_meta", "payload": "a string"},
        {"type": "session_meta", "payload": {"cwd": 5, "git": "main", "parent_thread_id": [1]}},
        {"type": "session_meta", "payload": {"cwd": "/late", "git": {"branch": 3}}},
        {"type": "turn_context", "payload": {"model": ["m"], "cwd": {"a": 1}}},
        {"type": "response_item", "payload": ["a", "list"]},
        item(type=["message"]),
        item(type="message", role=["user"], content="text"),
        item(type="message", role="user", content=7),
        item(type="message", role="user", content=[5, "bare", {"text": 3}, {"text": "Kept."}]),
        item(type="message", role="assistant", content="A string answer."),
        item(type="reasoning", summary={"text": "an object"}),
        item(type="function_call", name=5, arguments=7, call_id=["c"], namespace=3),
        item(type="function_call", name="shell", arguments='"a JSON string"', call_id="c1"),
        item(type="function_call", name="shell", arguments='{"command": [1, 2]}', call_id="c2"),
        item(type="function_call_output", call_id=4, output=4),
        item(type="custom_tool_call", name="exec", input={"not": "a string"}, call_id="c3"),
        item(type="custom_tool_call_output", call_id="c3", output=[4, {"text": ["x"]}]),
        event(type=["item_completed"]),
        event(type="item_completed", item="a string"),
        event(type="item_completed", item={"type": ["CommandExecution"]}),
        event(type="item_completed", item={"type": "CommandExecution", "command": 5}),
        event(
            type="item_completed",
            item={"type": "CommandExecution", "command": [1, None, "x"], "exit_code": "0"},
        ),
        event(type="item_completed", item={"type": "FileChange", "changes": ["/a.rs"]}),
        event(type="item_completed", item={"type": "FileChange", "changes": {"/a.rs": "add"}}),
        {"type": "compacted", "payload": {"message": ["not text"]}},
    ]
    raw = parse_session("codex", records)
    assert raw.n_records == len(records)
    assert raw.n_bad_lines == 0
    assert raw.n_unknown_records == 5
    # The first header is the one that counts, even when it holds nothing usable.
    assert (raw.cwd, raw.branch, raw.repo_url, raw.parent_session_id, raw.model) == (None,) * 5
    assert [(seq, b.kind, b.tool, b.text) for seq, b in _numbered(raw)] == [
        (10, "prompt", None, "Kept."),
        (11, "answer", None, "A string answer."),
        (13, "tool_call", None, "7"),
        (14, "tool_call", "shell", '"a JSON string"'),
        (15, "tool_call", "shell", '{"command":[1,2]}'),
        (16, "tool_result", None, ""),
        (17, "tool_call", "exec", '{"not":"a string"}'),
        (18, "tool_result", None, ""),
        (23, "command", None, "1 None x"),
        (25, "file_change", None, "update /a.rs"),
    ]
    assert all(record.ts is None for record in raw.records)
    rows = session_rows("codex", records)
    assert rows.session.n_events == 10
    assert [(c.command, c.program, c.ok) for c in rows.commands] == [("1 None x", "1", 1)]
    assert [(f.abs_path, f.op) for f in rows.file_touches] == [("/a.rs", "edit")]


# --- Codex: paths ------------------------------------------------------------------------


def test_codex_session_id_from_path() -> None:
    adapter = CodexAdapter()
    name = f"rollout-2026-01-02T10-00-00-{CODEX_SESSION_ID}"
    for path in (
        f"sessions/2026/01/02/{name}.jsonl",
        f"sessions/2026/01/02/{name}.jsonl.zst",
        f"archived_sessions/2026/01/02/{name}.jsonl",
        f"archived_sessions/2026/01/02/{name}.jsonl.zst",
        f"archived_sessions/{name}.jsonl",
    ):
        assert adapter.session_id(PurePath(path)) == CODEX_SESSION_ID, path
    for path in (
        f"sessions/rollout-2025-05-07-{CODEX_SESSION_ID}.json",  # the 2025 format
        f"sessions/2026/01/02/{name}.json",
        f"sessions/2026/01/02/{name}.jsonl.bak",
        f"logs/2026/01/02/{name}.jsonl",
        f"{name}.jsonl",
        "sessions/2026/01/02/notes.jsonl",
        "history.jsonl",
    ):
        assert adapter.session_id(PurePath(path)) is None, path


def test_codex_walks_only_session_folders() -> None:
    adapter = CodexAdapter()
    assert adapter.is_dir_included(PurePath("sessions"))
    assert adapter.is_dir_included(PurePath("sessions/2026/01"))
    assert adapter.is_dir_included(PurePath("archived_sessions/2026"))
    assert not adapter.is_dir_included(PurePath("log"))
    assert not adapter.is_dir_included(PurePath("memories/sessions"))


def test_codex_preference_order() -> None:
    adapter = CodexAdapter()
    name = f"rollout-2026-01-02T10-00-00-{CODEX_SESSION_ID}"
    paths = [
        PurePath(f"archived_sessions/2026/01/02/{name}.jsonl.zst"),
        PurePath(f"sessions/2026/01/02/{name}.jsonl.zst"),
        PurePath(f"archived_sessions/2026/01/02/{name}.jsonl"),
        PurePath(f"sessions/2026/01/02/{name}.jsonl"),
    ]
    # Uncompressed before compressed, then sessions/ before archived_sessions/.
    assert sorted(paths, key=adapter.preference) == [paths[3], paths[2], paths[1], paths[0]]


def test_codex_default_roots(
    cocomem_home: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = CodexAdapter()
    home = Path.home()
    assert adapter.default_roots() == []
    (home / ".codex").mkdir()
    assert adapter.default_roots() == []  # no sessions folder yet
    (home / ".codex" / "sessions").mkdir()
    assert adapter.default_roots() == [home / ".codex"]

    other = tmp_path / "codex-home"
    (other / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(other))
    assert adapter.default_roots() == [other]


def test_codex_decode_zst() -> None:
    adapter = CodexAdapter()
    text = to_bytes(sample_codex())
    plain = PurePath("sessions/2026/01/02/x.jsonl")
    packed = PurePath("sessions/2026/01/02/x.jsonl.zst")
    assert adapter.decode(plain, text) == text

    # A frame from a streaming writer does not record its size.
    stream = zstandard.ZstdCompressor().compressobj()
    frame = stream.compress(text) + stream.flush()
    assert zstandard.frame_content_size(frame) == -1
    assert adapter.decode(packed, frame) == text
    # A frame that records its size, and a file of two frames.
    assert adapter.decode(packed, zstandard.ZstdCompressor().compress(text)) == text
    half = len(text) // 2
    two = zstandard.ZstdCompressor().compress(text[:half]) + zstandard.ZstdCompressor().compress(
        text[half:]
    )
    assert adapter.decode(packed, two) == text


def test_codex_truncated_and_corrupt_zst() -> None:
    adapter = CodexAdapter()
    path = PurePath(f"sessions/2026/01/02/rollout-2026-01-02T10-00-00-{CODEX_SESSION_ID}.jsonl.zst")
    # Texts that do not compress away, so that the frame is long enough to cut.
    records: list[Record | str] = [codex_session_meta()]
    records += [codex_message("user", f"Message {i}: {stable_id(i) * 40}") for i in range(400)]
    stream = zstandard.ZstdCompressor().compressobj()
    frame = stream.compress(to_bytes(records)) + stream.flush()
    whole = adapter.parse(path, frame)
    assert whole.n_records == 401

    # A frame that is cut short, as a file that is still being written: the complete
    # lines before the cut are read, and the line the cut fell in is ignored.
    cut = adapter.parse(path, frame[: len(frame) * 2 // 3])
    assert 0 < cut.n_records < 401
    assert cut.n_bad_lines == 0
    assert cut.records == whole.records[: len(cut.records)]
    assert adapter.parse(path, frame[:5]).records == []

    # A corrupt frame is one clear error that names the file. The frame has a checksum
    # here, so that the damage is certain to be noticed.
    checked = zstandard.ZstdCompressor(write_checksum=True).compress(to_bytes(records))
    middle = len(checked) // 2
    corrupt = checked[:middle] + bytes(64) + checked[middle + 64 :]
    for data in (corrupt, b"this is not a zstd frame\n" * 4, frame + b"trailing bytes"):
        with pytest.raises(DecodeError, match="rollout-2026-01-02T10-00-00") as error:
            adapter.parse(path, data)
        assert isinstance(error.value, ValueError)
        assert isinstance(error.value.__cause__, zstandard.ZstdError)


# --- Codex: parsing ----------------------------------------------------------------------


def test_codex_session_fields_plain_and_compressed(tmp_path: Path) -> None:
    adapter = CodexAdapter()
    plain, packed = fixture_codex(), write_codex_compressed(tmp_path)
    raw = adapter.parse(PurePath(plain.relative_to(FIXTURE_CODEX_ROOT)), plain.read_bytes())
    assert raw == adapter.parse(PurePath(packed.relative_to(tmp_path)), packed.read_bytes())

    assert raw.session_id == CODEX_SESSION_ID
    assert raw.parent_session_id is None
    assert raw.cwd == "/home/dev/src/parser"
    assert raw.branch == "main"
    assert raw.repo_url == "https://github.com/acme/parser.git"
    assert raw.model == "gpt-test-1"
    assert raw.started_by == "user"
    assert raw.n_records == 16
    assert raw.n_bad_lines == 1  # the bare number
    assert raw.n_unknown_records == 0
    assert kinds(raw) == [
        (3, "injected"),
        (4, "prompt"),
        (5, "thinking"),
        (7, "tool_call"),
        (8, "command"),
        (9, "tool_result"),
        (10, "tool_call"),
        (11, "command"),
        (12, "tool_result"),
        (13, "file_change"),
        (15, "answer"),
    ]
    # The timestamp is the one on the outer line object.
    assert raw.records[0].ts == "2026-01-02T11:00:03.000Z"


def test_codex_messages_and_reasoning() -> None:
    records = [
        codex_session_meta(),
        codex_message("developer", "Harness instructions."),
        codex_message("user", ["<environment_context>ctx</environment_context>", "Typed text."]),
        codex_message("user", "[external note]"),
        codex_message("user", "<details>not a harness tag</details>"),
        codex_message("system", "Another role."),
        codex_reasoning(),  # an empty summary gives nothing
        codex_reasoning("First thought.", "Second thought."),
        codex_message("assistant", "The answer."),
    ]
    raw = parse_session("codex", records)
    assert [(seq, b.kind, b.text) for seq, b in _numbered(raw)] == [
        (2, "injected", "<environment_context>ctx</environment_context>"),
        (2, "prompt", "Typed text."),
        (3, "prompt", "[external note]"),
        (4, "prompt", "<details>not a harness tag</details>"),
        (7, "thinking", "First thought."),
        (7, "thinking", "Second thought."),
        (8, "answer", "The answer."),
    ]
    assert raw.n_unknown_records == 0


def test_codex_harness_text_before_the_prompt_is_split_off() -> None:
    context = "<environment_context>\n<cwd>/repo</cwd>\n</environment_context>"
    skill = '<skill name="review">\nHow to review.\n</skill>'
    header = "[Referenced session: 1f2e — Lexer fix]"
    cases: list[tuple[str, list[tuple[str, str]]]] = [
        (context, [("injected", context)]),
        (
            f"{context}\n{skill}\n\nFix the lexer.",
            [("injected", f"{context}\n{skill}"), ("prompt", "Fix the lexer.")],
        ),
        (f"{header}\n\nGo on with it.", [("injected", header), ("prompt", "Go on with it.")]),
        (
            "[Message from session: 1f2e] Done.",
            [("agent_message", "[Message from session: 1f2e] Done.")],
        ),
        (
            "<turn_aborted>The user stopped the turn.</turn_aborted>",
            [("injected", "<turn_aborted>The user stopped the turn.</turn_aborted>")],
        ),
        (
            "<subagent_notification>{}</subagent_notification>",
            [("injected", "<subagent_notification>{}</subagent_notification>")],
        ),
        (
            "<recommended_plugins>a</recommended_plugins><guardian_tool_descriptions>b</guardian_tool_descriptions><user_instructions>c</user_instructions>Go.",
            [
                (
                    "injected",
                    "<recommended_plugins>a</recommended_plugins><guardian_tool_descriptions>b</guardian_tool_descriptions><user_instructions>c</user_instructions>",
                ),
                ("prompt", "Go."),
            ],
        ),
        # A Claude Code wrapper is not one Codex writes.
        (
            "<system-reminder>x</system-reminder> hi",
            [("prompt", "<system-reminder>x</system-reminder> hi")],
        ),
        ("<environment_context>never closed", [("prompt", "<environment_context>never closed")]),
    ]
    records: list[Record | str] = [codex_message("user", text) for text, _ in cases]
    raw = parse_session("codex", records)
    assert texts_by_record(raw, len(cases)) == [expected for _, expected in cases]

    # In a thread another agent started, what remains is the task.
    raw = parse_session("codex", [codex_session_meta(thread_source="subagent"), *records])
    assert texts_by_record(raw, len(cases) + 1)[1:] == [
        [("task" if kind == "prompt" else kind, text) for kind, text in expected]
        for _, expected in cases
    ]


def test_codex_agent_messages() -> None:
    wrong_types = codex_response_item(
        "agent_message",
        author=5,
        recipient=["b"],
        content=[7, {"type": "input_text", "text": 3}, {"type": "input_text", "text": "Kept."}],
    )
    records = [
        codex_session_meta(),
        codex_agent_message("scout", "lead", "The parser tests pass."),
        codex_agent_message(
            "lead", "scout", ["Check the lexer too.", "Then report."], encrypted=True
        ),
        codex_agent_message("scout", "lead", [], encrypted=True),  # nothing visible
        codex_agent_message("scout", "lead", "   "),
        codex_response_item("agent_message", author="a", recipient="b", content="not a list"),
        wrong_types,
    ]
    raw = parse_session("codex", records)
    assert [(seq, b.kind, b.text) for seq, b in _numbered(raw)] == [
        (1, "agent_message", "from scout to lead\nThe parser tests pass."),
        (2, "agent_message", "from lead to scout\nCheck the lexer too.\nThen report."),
        (6, "agent_message", "from unknown to unknown\nKept."),
    ]
    assert "ZW5jcnlwdGVk" not in str(raw.records)
    assert raw.n_unknown_records == 0


def test_codex_tool_calls_and_outputs() -> None:
    records = [
        codex_function_call("shell", {"command": ["bash", "-lc", "ls src"]}, "c1"),
        codex_function_output("c1", "a.rs\nb.rs"),
        codex_function_call("exec_command", {"cmd": "cargo build", "yield_time_ms": 1000}, "c2"),
        codex_function_output(
            "c2", [{"type": "input_text", "text": "ok"}, {"type": "input_text", "text": "done"}]
        ),
        codex_function_call("update_plan", {"plan": [{"step": "one"}]}, "c3"),
        codex_function_call("search", {"query": "x"}, "c4", namespace="mcp__cocomem__"),
        codex_function_call("mcp__tracker__find", {"q": "y"}, "c5", namespace="mcp__tracker"),
        codex_function_call("broken", "{not json", "c6"),
    ]
    got = blocks(parse_session("codex", records))
    assert [(b.kind, b.tool, b.tool_call_id, b.text) for b in got] == [
        ("tool_call", "shell", "c1", "ls src"),
        ("tool_result", None, "c1", "a.rs\nb.rs"),
        ("tool_call", "exec_command", "c2", "cargo build"),
        ("tool_result", None, "c2", "ok\ndone"),
        ("tool_call", "update_plan", "c3", '{"plan":[{"step":"one"}]}'),
        ("tool_call", "mcp__cocomem__search", "c4", '{"query":"x"}'),
        ("tool_call", "mcp__tracker__find", "c5", '{"q":"y"}'),
        ("tool_call", "broken", "c6", "{not json"),
    ]
    assert got[0].tool_input == {"command": ["bash", "-lc", "ls src"]}


def test_codex_completion_items() -> None:
    records = [
        codex_command("make test", 0),
        codex_command(["/bin/zsh", "-c", "make lint"], 2),
        codex_command(["git", "status", "--short"], 0),
        codex_file_change(
            {"/repo/new.rs": "add", "/repo/old.rs": "update", "/repo/gone.rs": "delete"}
        ),
        codex_event("item_completed", item={"type": "McpToolCall", "id": "m1"}),
        codex_event("item_completed", item={"type": "AgentMessage", "text": "repeats the answer"}),
        codex_event("task_started"),
        codex_event("token_count"),
    ]
    raw = parse_session("codex", records)
    got = blocks(raw)
    assert [(b.kind, b.text, b.is_error) for b in got] == [
        ("command", "make test", False),
        ("command", "make lint", True),
        ("command", "git status --short", False),
        (
            "file_change",
            "add /repo/new.rs\nupdate /repo/old.rs\ndelete /repo/gone.rs",
            False,
        ),
    ]
    assert got[3].changes == [
        ("/repo/new.rs", "write"),
        ("/repo/old.rs", "edit"),
        ("/repo/gone.rs", "delete"),
    ]
    assert [b.ok for b in got] == [None, None, None, True]
    # Completion items carry no call id, so nothing pairs them with a tool call.
    assert all(b.tool_call_id is None and b.tool is None for b in got)
    assert raw.n_unknown_records == 0


def test_codex_file_change_status_and_types() -> None:
    no_status = codex_file_change({"/repo/a.rs": "update"})
    del no_status["payload"]["item"]["status"]
    records = [
        codex_file_change({"/repo/a.rs": "update"}),
        codex_file_change({"/repo/a.rs": "delete"}, status="failed"),
        codex_file_change({"/repo/a.rs": "add"}, status="declined"),
        codex_file_change({"/repo/a.rs": "rename"}),  # a type not seen: a change of the file
        no_status,
    ]
    got = blocks(parse_session("codex", records))
    assert [(b.changes, b.ok) for b in got] == [
        ([("/repo/a.rs", "edit")], True),
        ([("/repo/a.rs", "delete")], False),
        ([("/repo/a.rs", "write")], False),
        ([("/repo/a.rs", "edit")], True),
        ([("/repo/a.rs", "edit")], None),
    ]


def test_codex_known_and_unknown_types() -> None:
    records = [
        codex_session_meta(),
        codex_turn_context(),
        codex_line("token_usage_record", {}),
        codex_line("world_state", {}),
        codex_line("inter_agent_communication_metadata", {}),
        codex_response_item("additional_tools", tools=[]),
        codex_response_item("configuration_update"),
        codex_response_item("agent_message", author="a", recipient="b", content=[]),
        codex_event("thread_settings_applied"),
        codex_line("hologram", {}),
        codex_response_item("hologram_item"),
        codex_event("hologram_event"),
        "17",
    ]
    raw = parse_session("codex", records)
    assert raw.records == []
    assert raw.n_records == 12
    assert raw.n_unknown_records == 3
    assert raw.n_bad_lines == 1


def test_codex_thread_started_by_another_agent() -> None:
    parent = "0199ffff-0000-7000-8000-000000000000"
    records = [
        codex_session_meta(parent_thread_id=parent, agent_nickname="scout"),
        codex_message("user", "Survey the parser tests."),
        codex_message("assistant", "Surveyed."),
    ]
    raw = parse_session("codex", records)
    assert raw.parent_session_id == parent
    assert raw.agent_name == "scout"
    assert raw.started_by == "agent"
    assert kinds(raw) == [(1, "task"), (2, "answer")]


def test_codex_started_by() -> None:
    parent = "0199ffff-0000-7000-8000-000000000000"
    cases: list[tuple[dict[str, str], str | None, str]] = [
        ({"thread_source": "user"}, "user", "prompt"),
        ({"parent_thread_id": parent}, "agent", "task"),
        ({"thread_source": "subagent"}, "agent", "task"),
        ({"thread_source": "guardian_review"}, "agent", "task"),
        ({"thread_source": "subagent", "parent_thread_id": parent}, "agent", "task"),
        ({"thread_source": "user", "parent_thread_id": parent}, "user", "prompt"),
        ({}, None, "prompt"),  # an older header
        ({"thread_source": "something-new"}, None, "prompt"),
    ]
    for fields, started_by, kind in cases:
        records = [codex_session_meta(**fields), codex_message("user", "Survey the tests.")]
        raw = parse_session("codex", records)
        assert (raw.started_by, kinds(raw)) == (started_by, [(1, kind)]), fields
        assert session_rows("codex", records).session.started_by == started_by, fields
    # A file with no header does not say.
    assert parse_session("codex", [codex_message("user", "Hello.")]).started_by is None


def test_parse_rejects_a_path_that_is_not_a_session() -> None:
    with pytest.raises(ValueError):
        ClaudeCodeAdapter().parse(PurePath("notes.jsonl"), b"")
    with pytest.raises(ValueError):
        CodexAdapter().parse(PurePath("sessions/notes.jsonl"), b"")


def _numbered(raw: RawSession) -> list[tuple[int, RawBlock]]:
    return [(record.seq, block) for record in raw.records for block in record.blocks]


def test_codex_compaction_record_is_a_summary() -> None:
    records = [
        codex_session_meta(),
        codex_message("user", "please continue"),
        {
            "timestamp": "2026-07-21T10:00:00Z",
            "type": "compacted",
            "payload": {
                "message": "Earlier: we fixed the lexer.",
                "replacement_history": [],
                "window_number": 2,
            },
        },
        {
            "timestamp": "2026-07-21T10:00:01Z",
            "type": "response_item",
            "payload": {"type": "tool_search_call", "call_id": "c1", "arguments": {"query": "x"}},
        },
        {
            "timestamp": "2026-07-21T10:00:02Z",
            "type": "response_item",
            "payload": {"type": "tool_search_output", "call_id": "c1", "tools": []},
        },
    ]
    rel = PurePath(
        "sessions/2026/07/21/rollout-2026-07-21T10-00-00-0199aaaa-bbbb-7ccc-8ddd-eeeeeeeeeeee.jsonl"
    )
    raw = CodexAdapter().parse(rel, to_bytes(records))
    assert raw.n_unknown_records == 0
    summaries = [b for r in raw.records for b in r.blocks if b.kind == "summary"]
    assert [b.text for b in summaries] == ["Earlier: we fixed the lexer."]
