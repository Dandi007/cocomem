"""Tests for CJK trigram/LIKE search and T3 Code delegated prompt classification."""

from __future__ import annotations

import json
import sqlite3
from pathlib import PurePath
from typing import Any

from cocomem import model, normalize, store
from cocomem.adapters.antigravity import AntigravityAdapter
from cocomem.adapters.base import typed_text_kind
from cocomem.adapters.codex import CodexAdapter
from cocomem.paths import Paths
from cocomem.settings import SourceSpec
from cocomem.store import Scope
from store_builder import Ev, add_session, create_store

APP = "github.com/acme/app"
OTHER = "github.com/acme/other"


def _sid(n: int) -> str:
    return f"{n:08x}-c123-4222-8333-444444444444"


def test_cjk_trigram_and_short_like_search(cocomem_home: Paths) -> None:
    conn: sqlite3.Connection = create_store(cocomem_home)
    try:
        add_session(
            conn,
            _sid(1),
            [
                Ev("prompt", "智能体记忆系统的架构设计与bitter lesson实测"),
                Ev("answer", "我们采用薄 Fork cocomem 方案，补充中文检索与100%_测试"),
                Ev("prompt", "alpha only here"),
                Ev("answer", "alphabet soup"),
            ],
            project_id=APP,
        )
        add_session(
            conn,
            _sid(2),
            [Ev("prompt", "另一个项目的记忆归档笔记")],
            project_id=OTHER,
        )
    finally:
        conn.close()

    with store.open_reader(cocomem_home) as reader:

        def seqs(query: str, **options: Any) -> list[int]:
            res = store.search(reader, query, scope=Scope(project=APP), **options)
            return sorted(h.seq for h in res.hits)

        # >= 3 char CJK via events_fts_trigram
        assert seqs("记忆系统") == [0]
        assert seqs("智能体") == [0]
        assert seqs("架构设计") == [0]
        assert seqs("智能体 bitter") == [0]
        assert seqs("中文检索") == [1]

        # 1-2 char CJK via scoped LIKE fallback
        assert seqs("记忆") == [0]
        assert seqs("方案") == [1]
        assert seqs("方案 中文") == [1]
        assert seqs("记忆 OR 方案") == [0, 1]

        # Widening on multi-term short CJK when AND finds nothing
        widened = store.search(reader, "记忆 不存在", scope=Scope(project=APP))
        assert widened.widened is True
        assert [h.seq for h in widened.hits] == [0]

        # Mixed >=3 char + <3 char CJK
        assert seqs("记忆 bitter") == [0]
        mixed_widen = store.search(reader, "记忆系统 方案", scope=Scope(project=APP))
        assert mixed_widen.widened is True
        assert sorted(h.seq for h in mixed_widen.hits) == [0, 1]

        # Escaping % and _ in LIKE fallback (count=True never widens)
        assert store.search(reader, "中文 100%_", scope=Scope(project=APP), count=True).total == 1
        assert store.search(reader, "中文 100%X", scope=Scope(project=APP), count=True).total == 0
        assert seqs("_测") == [1]
        assert seqs("Z测") == []
        assert seqs("%_测") == [1]
        assert seqs("X_测") == []

        # Count & count_by on both trigram and LIKE paths
        c_tri = store.search(reader, "记忆系统", scope=Scope(), count=True)
        assert c_tri.total == 1
        c_like = store.search(reader, "记忆", scope=Scope(), count=True, count_by="project")
        assert c_like.total == 2
        assert len(c_like.groups) == 2

        # other_projects_hits on LIKE fallback
        other_res = store.search(reader, "归档", scope=Scope(project=APP))
        assert other_res.hits == []
        assert other_res.other_projects_hits == 1

        # Listing & sort newest on LIKE fallback
        listed = store.search(
            reader, "记忆", scope=Scope(), listing=True, sort=store.SORT_NEWEST
        )
        assert len(listed.hits) == 2
        assert all(h.snippet for h in listed.hits)

        # Mixed AND/OR widening on LIKE fallback (matches FTS5 build_match semantics)
        for sort_mode in (store.SORT_RANK, store.SORT_NEWEST):
            or_widen = store.search(
                reader, "记忆 缺失 OR 虚构", scope=Scope(project=APP), sort=sort_mode
            )
            assert or_widen.widened is True
            assert [h.seq for h in or_widen.hits] == [0]
        or_widen_list = store.search(
            reader, "记忆 缺失 OR 虚构", scope=Scope(project=APP), listing=True
        )
        assert or_widen_list.widened is True
        assert [h.seq for h in or_widen_list.hits] == [0]
        # count=True must still NOT widen on mixed AND/OR
        or_count = store.search(reader, "记忆 缺失 OR 虚构", scope=Scope(project=APP), count=True)
        assert or_count.total == 0
        # Pure OR query does not claim widened=True
        pure_or = store.search(reader, "记忆 OR 虚构", scope=Scope(project=APP))
        assert pure_or.widened is False
        assert [h.seq for h in pure_or.hits] == [0]

        # Very long repeated short-term LIKE query & mixed long+short query must not overflow depth
        long_q = " ".join(["记忆"] * 1005)
        assert seqs(long_q) == [0]
        mixed_long_q = "记忆系统 " + " ".join(["记忆"] * 1005)
        assert seqs(mixed_long_q) == [0]
        assert store.search(reader, mixed_long_q, scope=Scope(project=APP), count=True).total == 1
        assert (
            len(
                store.search(
                    reader, mixed_long_q, scope=Scope(project=APP), sort=store.SORT_NEWEST
                ).hits
            )
            == 1
        )
        assert (
            len(store.search(reader, mixed_long_q, scope=Scope(project=APP), listing=True).hits)
            == 1
        )

        # Whole-word English semantics preserved on events_fts (alpha != alphabet)
        assert seqs("alpha") == [2]


def test_t3_delegated_prompt_classified_as_task_and_agent_started() -> None:
    msg = (
        '[T3 Code: the agent in T3 thread "abc-123" sent this message, not the user.]\n\n'
        "Perform a strict read-only review."
    )
    assert typed_text_kind(msg, model.KIND_PROMPT) == model.KIND_TASK
    wrapped_msg = (
        "<t3_code_instructions>rules</t3_code_instructions>\n\n"
        f"<user_request>\n{msg}\n</user_request>"
    )
    assert typed_text_kind(wrapped_msg, model.KIND_PROMPT) == model.KIND_TASK

    # Negative cases: human quoting or asking about T3 delegated prompts must stay prompt
    quoted_block = (
        "请解释下面这段代码里的示例：\n```xml\n"
        f"<user_request>\n{msg}\n</user_request>\n```"
    )
    assert typed_text_kind(quoted_block, model.KIND_PROMPT) == model.KIND_PROMPT
    quoted_bare = f"为什么日志里会出现 {msg}"
    assert typed_text_kind(quoted_bare, model.KIND_PROMPT) == model.KIND_PROMPT
    incomplete_prefix = "[T3 Code: the agent in T3 thread 是什么意思？"
    assert typed_text_kind(incomplete_prefix, model.KIND_PROMPT) == model.KIND_PROMPT
    wrapped_human_quoting_xml = (
        "<t3_code_instructions>outer rules</t3_code_instructions>\n\n"
        "<user_request>\n请帮我解释这个 XML 示例：\n"
        "<t3_code_instructions>inner</t3_code_instructions>\n"
        f"<user_request>\n{msg}\n</user_request>\n</user_request>"
    )
    assert typed_text_kind(wrapped_human_quoting_xml, model.KIND_PROMPT) == model.KIND_PROMPT
    same_line_question = (
        '[T3 Code: the agent in T3 thread "abc-123" sent this message, not the user.] '
        "这行是什么意思？"
    )
    assert typed_text_kind(same_line_question, model.KIND_PROMPT) == model.KIND_PROMPT

    # Codex rollout whose session_meta says thread_source="user", but turn 0 is T3 delegated
    rollout_lines = [
        {
            "type": "session_meta",
            "timestamp": "2026-12-16T06:00:00.000Z",
            "payload": {"cwd": "/data/vault", "thread_source": "user"},
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-16T06:00:01.000Z",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": msg}],
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-16T06:00:02.000Z",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "APPROVE"}],
            },
        },
    ]
    data = ("\n".join(json.dumps(x) for x in rollout_lines) + "\n").encode("utf-8")
    rel = PurePath(
        "sessions/2026/12/16/rollout-2026-12-16-01a27d91-940d-7c80-b3c2-930100627f7f.jsonl"
    )
    raw = CodexAdapter().parse(rel, data)
    rows = normalize.normalize(
        raw,
        model.Checkout(project_id="vault", project_name="vault", checkout_root="/data/vault"),
        SourceSpec(name="codex", agent="codex", root="/data/codex/.codex"),
        raw_path=str(rel),
        raw_compressed=False,
    )
    assert rows.session.started_by == model.STARTED_BY_AGENT
    assert rows.session.n_prompts == 0
    assert any(e.kind == model.KIND_TASK for e in rows.events)
    assert not any(e.kind == model.KIND_PROMPT for e in rows.events)

    # Antigravity transcript where human starts turn 0 and T3 sends delegated msg on turn 1
    agy_lines = [
        {
            "step_index": 0,
            "type": "CORTEX_STEP_TYPE_USER_INPUT",
            "source": "CORTEX_STEP_SOURCE_USER_EXPLICIT",
            "created_at": "2026-12-16T06:00:00.000Z",
            "content": "<USER_REQUEST>帮我做调研</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "CORTEX_STEP_TYPE_USER_INPUT",
            "source": "CORTEX_STEP_SOURCE_USER_EXPLICIT",
            "created_at": "2026-12-16T06:01:00.000Z",
            "content": f"<USER_REQUEST>{msg}</USER_REQUEST>",
        },
    ]
    agy_data = ("\n".join(json.dumps(x) for x in agy_lines) + "\n").encode("utf-8")
    agy_rel = PurePath(
        "brain/64551e41-17d5-4517-a3ea-daaf1f26d79b/.system_generated/logs/transcript_full.jsonl"
    )
    agy_raw = AntigravityAdapter().parse(agy_rel, agy_data)
    agy_rows = normalize.normalize(
        agy_raw,
        model.Checkout(project_id="vault", project_name="vault", checkout_root="/data/vault"),
        SourceSpec(name="agy-t3", agent="antigravity", root="/tmp"),
        raw_path=str(agy_rel),
        raw_compressed=False,
    )
    assert agy_rows.session.started_by == model.STARTED_BY_USER
    assert agy_rows.session.n_prompts == 1
    assert [e.kind for e in agy_rows.events if e.kind in (model.KIND_PROMPT, model.KIND_TASK)] == [
        model.KIND_PROMPT,
        model.KIND_TASK,
    ]
