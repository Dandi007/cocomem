"""Tests for scripts/l0_mirror.sh lossless L0 raw-session mirror."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "l0_mirror.sh"


def _make_wal_sqlite(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, body TEXT)")
    conn.execute("INSERT INTO sessions VALUES ('s1', '原始对话内容')")
    conn.commit()
    # Keep a second writer transaction committed in WAL without explicit truncate
    conn.execute("INSERT INTO sessions VALUES ('s2', 'second row')")
    conn.commit()
    conn.close()


def test_l0_mirror_append_only_readonly_and_sqlite_backup(tmp_path: Path) -> None:
    claude = tmp_path / "src" / "claude"
    (claude / "proj-a").mkdir(parents=True)
    claude_file = claude / "proj-a" / "sess1.jsonl"
    claude_file.write_text('{"role":"user","text":"hello"}\n', encoding="utf-8")
    (claude / "proj-a" / "ignore.tmp").write_text("skip me", encoding="utf-8")

    codex = tmp_path / "src" / "codex"
    (codex / "sessions" / "2026" / "12").mkdir(parents=True)
    (codex / "archived_sessions").mkdir(parents=True)
    (codex / "sessions" / "2026" / "12" / "rollout-1.jsonl").write_text("{}\n", encoding="utf-8")
    (codex / "archived_sessions" / "rollout-old.jsonl").write_text("{}\n", encoding="utf-8")
    (codex / "logs_2.sqlite").write_text("tracing should not be copied", encoding="utf-8")

    t3_agy = tmp_path / "src" / "t3_agy"
    (t3_agy / "hash1" / "antigravity-acp" / "brain" / "conv1" / ".system_generated" / "logs").mkdir(
        parents=True
    )
    (
        t3_agy
        / "hash1"
        / "antigravity-acp"
        / "brain"
        / "conv1"
        / ".system_generated"
        / "logs"
        / "transcript_full.jsonl"
    ).write_text('{"step":1}\n', encoding="utf-8")
    (t3_agy / "hash1" / "antigravity-acp" / "brain" / "conv1" / "big.png").write_bytes(b"PNG")

    standalone_agy = tmp_path / "src" / "standalone_agy"
    (standalone_agy / "conv2" / ".system_generated" / "logs").mkdir(parents=True)
    (
        standalone_agy / "conv2" / ".system_generated" / "logs" / "transcript.jsonl"
    ).write_text('{"step":2}\n', encoding="utf-8")

    opencode_db = tmp_path / "src" / "opencode.db"
    _make_wal_sqlite(opencode_db)

    mirror_dir = tmp_path / "mirror"
    env = dict(os.environ)
    env.update(
        {
            "L0_MIRROR_DIR": str(mirror_dir),
            "L0_CLAUDE_DIR": str(claude),
            "L0_CODEX_DIR": str(codex),
            "L0_T3_AGY_DIR": str(t3_agy),
            "L0_STANDALONE_AGY_DIR": str(standalone_agy),
            "L0_OPENCODE_DB": str(opencode_db),
        }
    )

    # 1. Dry run must not write anything to mirror_dir
    dry = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry.returncode == 0, dry.stderr
    assert not mirror_dir.exists()

    # Record source mtime before real mirror
    orig_mtime_ns = claude_file.stat().st_mtime_ns
    orig_db_mtime_ns = opencode_db.stat().st_mtime_ns

    # 2. Real mirror run
    res = subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr

    # Source files must remain untouched
    assert claude_file.stat().st_mtime_ns == orig_mtime_ns
    assert opencode_db.stat().st_mtime_ns == orig_db_mtime_ns

    # Verify expected files mirrored and non-L0 artifacts excluded
    mirrored_claude = mirror_dir / "claude" / "projects" / "proj-a" / "sess1.jsonl"
    assert mirrored_claude.is_file()
    assert not (mirror_dir / "claude" / "projects" / "proj-a" / "ignore.tmp").exists()
    assert (mirror_dir / "codex" / "sessions" / "2026" / "12" / "rollout-1.jsonl").is_file()
    assert (mirror_dir / "codex" / "archived_sessions" / "rollout-old.jsonl").is_file()
    assert not (mirror_dir / "codex" / "logs_2.sqlite").exists()
    assert (
        mirror_dir
        / "t3_antigravity"
        / "hash1"
        / "antigravity-acp"
        / "brain"
        / "conv1"
        / ".system_generated"
        / "logs"
        / "transcript_full.jsonl"
    ).is_file()
    assert not (
        mirror_dir / "t3_antigravity" / "hash1" / "antigravity-acp" / "brain" / "conv1" / "big.png"
    ).exists()
    assert (
        mirror_dir
        / "standalone_antigravity"
        / "conv2"
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    ).is_file()

    # Verify SQLite backup integrity & contents
    backed_db = mirror_dir / "opencode" / "opencode.db"
    assert backed_db.is_file()
    chk = sqlite3.connect(backed_db)
    try:
        assert chk.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        rows = chk.execute("SELECT id, body FROM sessions ORDER BY id").fetchall()
        assert rows == [("s1", "原始对话内容"), ("s2", "second row")]
    finally:
        chk.close()

    # Verify status JSON
    status = json.loads((mirror_dir / "mirror-status.json").read_text(encoding="utf-8"))
    assert status["ok"] is True
    assert status["failures"] == 0
    assert len(status["sources"]) == 5

    # 3. Append-only invariant: deleting source file must NOT delete mirrored file on next run
    claude_file.unlink()
    res2 = subprocess.run(
        ["bash", str(SCRIPT), "--sources", "claude"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res2.returncode == 0, res2.stderr
    assert mirrored_claude.is_file()
