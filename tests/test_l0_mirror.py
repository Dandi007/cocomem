"""Tests for scripts/l0_mirror.sh lossless L0 raw-session mirror."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path, PurePath

from cocomem.adapters.antigravity import AntigravityAdapter
from cocomem.adapters.codex import CodexAdapter

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "l0_mirror.sh"


def _open_active_wal_sqlite(db_path: Path) -> sqlite3.Connection:
    """Create a WAL-mode SQLite DB and return a live open writer connection."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, body TEXT)")
    conn.execute("INSERT INTO sessions VALUES ('s1', '原始对话内容')")
    conn.commit()
    conn.execute("INSERT INTO sessions VALUES ('s2', 'second row')")
    conn.commit()
    return conn


def test_l0_mirror_lossless_snapshots_zst_shrink_and_adapters(tmp_path: Path) -> None:
    claude = tmp_path / "src" / "claude"
    (claude / "proj-a").mkdir(parents=True)
    claude_file = claude / "proj-a" / "sess1.jsonl"
    original_claude_text = '{"role":"user","text":"hello world with longer original content"}\n'
    claude_file.write_text(original_claude_text, encoding="utf-8")
    (claude / "proj-a" / "ignore.tmp").write_text("skip me", encoding="utf-8")

    codex = tmp_path / "src" / "codex"
    (codex / "sessions" / "2026" / "12").mkdir(parents=True)
    (codex / "archived_sessions").mkdir(parents=True)
    zst_active_rel = PurePath(
        "sessions/2026/12/rollout-2026-12-16-01a27d91-940d-7c80-b3c2-930100627f7f.jsonl.zst"
    )
    zst_arch_rel = PurePath(
        "archived_sessions/rollout-2026-12-15-01a27d91-940d-7c80-b3c2-930100627f80.jsonl.zst"
    )
    assert CodexAdapter().session_id(zst_active_rel) is not None
    assert CodexAdapter().session_id(zst_arch_rel) is not None
    (codex / "sessions" / "2026" / "12" / "rollout-1.jsonl").write_text("{}\n", encoding="utf-8")
    (codex / zst_active_rel).write_bytes(b"fake-zst-active")
    (codex / zst_arch_rel).write_bytes(b"fake-zst-archived")
    (codex / "logs_2.sqlite").write_text("tracing should not be copied", encoding="utf-8")

    t3_agy = tmp_path / "src" / "t3_agy"
    (
        t3_agy
        / "hash1"
        / "antigravity-acp"
        / "brain"
        / "conv1"
        / ".system_generated"
        / "logs"
    ).mkdir(parents=True)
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
    writer_conn = _open_active_wal_sqlite(opencode_db)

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

    try:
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

        orig_mtime_ns = claude_file.stat().st_mtime_ns
        orig_db_mtime_ns = opencode_db.stat().st_mtime_ns

        # 2. Real mirror run while WAL writer connection is still open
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

        # Verify Claude + Codex (.jsonl and .jsonl.zst)
        mirrored_claude = mirror_dir / "claude" / "projects" / "proj-a" / "sess1.jsonl"
        assert mirrored_claude.is_file()
        assert not (mirror_dir / "claude" / "projects" / "proj-a" / "ignore.tmp").exists()
        assert (mirror_dir / "codex" / "sessions" / "2026" / "12" / "rollout-1.jsonl").is_file()
        assert (mirror_dir / "codex" / zst_active_rel).read_bytes() == b"fake-zst-active"
        assert (mirror_dir / "codex" / zst_arch_rel).read_bytes() == b"fake-zst-archived"
        assert not (mirror_dir / "codex" / "logs_2.sqlite").exists()

        # Verify Antigravity mirror paths satisfy AntigravityAdapter directly
        agy_adapter = AntigravityAdapter()
        sa_root = mirror_dir / "standalone_antigravity"
        sa_rel = PurePath("brain/conv2/.system_generated/logs/transcript.jsonl")
        assert (sa_root / sa_rel).is_file()
        assert agy_adapter.is_dir_included(PurePath("brain"))
        assert agy_adapter.is_dir_included(PurePath("brain/conv2"))
        assert agy_adapter.session_id(sa_rel) == "conv2"

        t3_file = (
            mirror_dir
            / "t3_antigravity"
            / "hash1"
            / "antigravity-acp"
            / "brain"
            / "conv1"
            / ".system_generated"
            / "logs"
            / "transcript_full.jsonl"
        )
        assert t3_file.is_file()
        assert not (
            mirror_dir
            / "t3_antigravity"
            / "hash1"
            / "antigravity-acp"
            / "brain"
            / "conv1"
            / "big.png"
        ).exists()

        # Verify OpenCode immutable snapshot + latest symlink
        latest_db = mirror_dir / "opencode" / "opencode.db"
        assert latest_db.is_symlink()
        snaps_1 = sorted((mirror_dir / "opencode" / "snapshots").glob("opencode-*.db"))
        assert len(snaps_1) == 1
        chk1 = sqlite3.connect(latest_db)
        try:
            assert chk1.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert chk1.execute("SELECT id, body FROM sessions ORDER BY id").fetchall() == [
                ("s1", "原始对话内容"),
                ("s2", "second row"),
            ]
        finally:
            chk1.close()

        # Verify status JSON fields (ok, complete, skipped, failures)
        status = json.loads((mirror_dir / "mirror-status.json").read_text(encoding="utf-8"))
        assert status["ok"] is True
        assert status["complete"] is True
        assert status["failures"] == 0
        assert status["skipped"] == 0
        assert len(status["sources"]) == 5

        # 3. OpenCode lossless invariant: deleting s1 upstream still preserves s1 in snapshot 1
        writer_conn.execute("DELETE FROM sessions WHERE id = 's1'")
        writer_conn.commit()
        res_oc = subprocess.run(
            ["bash", str(SCRIPT), "--sources", "opencode"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_oc.returncode == 0, res_oc.stderr
        snaps_2 = sorted((mirror_dir / "opencode" / "snapshots").glob("opencode-*.db"))
        assert len(snaps_2) == 2
        with sqlite3.connect(snaps_1[0]) as old_snap:
            assert old_snap.execute("SELECT id FROM sessions ORDER BY id").fetchall() == [
                ("s1",),
                ("s2",),
            ]
        with sqlite3.connect(latest_db) as cur_snap:
            assert cur_snap.execute("SELECT id FROM sessions ORDER BY id").fetchall() == [("s2",)]

        # 4. JSONL append vs non-append rewrite (same-size & regrow-larger) preservation
        # 4a. Normal append must create zero _preserved copies
        appended_text = original_claude_text + '{"role":"assistant","text":"reply"}\n'
        claude_file.write_text(appended_text, encoding="utf-8")
        res_append = subprocess.run(
            ["bash", str(SCRIPT), "--sources", "claude"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_append.returncode == 0, res_append.stderr
        assert not (mirror_dir / "_preserved").exists()

        # 4b. Non-append rewrite that is LARGER than previous copy still preserves old copy
        rewritten_larger = '{"rewritten":true,"pad":"' + ("X" * len(appended_text)) + '"}\n'
        assert len(rewritten_larger) > len(appended_text)
        claude_file.write_text(rewritten_larger, encoding="utf-8")
        res_rewrite = subprocess.run(
            ["bash", str(SCRIPT), "--sources", "claude"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_rewrite.returncode == 0, res_rewrite.stderr
        assert mirrored_claude.read_text(encoding="utf-8") == rewritten_larger
        preserved = list((mirror_dir / "_preserved").rglob("sess1.jsonl"))
        assert len(preserved) == 1
        assert preserved[0].read_text(encoding="utf-8") == appended_text

        # 4c. Same-size rewrite with IDENTICAL mtime_ns must preserve old copy AND update mirror
        prev_st = mirrored_claude.stat()
        rewritten_same = '{"rewritten":true,"pad":"' + ("Y" * len(appended_text)) + '"}\n'
        assert len(rewritten_same) == len(rewritten_larger)
        claude_file.write_text(rewritten_same, encoding="utf-8")
        os.utime(claude_file, ns=(prev_st.st_atime_ns, prev_st.st_mtime_ns))
        res_same = subprocess.run(
            ["bash", str(SCRIPT), "--sources", "claude"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_same.returncode == 0, res_same.stderr
        assert mirrored_claude.read_text(encoding="utf-8") == rewritten_same
        preserved_texts = sorted(
            p.read_text(encoding="utf-8") for p in (mirror_dir / "_preserved").rglob("sess1.jsonl")
        )
        assert rewritten_larger in preserved_texts

        # 4d. Shrink (truncation) must preserve previous copy AND update mirror
        shrunk_text = '{"short":1}\n'
        claude_file.write_text(shrunk_text, encoding="utf-8")
        res_shrink = subprocess.run(
            ["bash", str(SCRIPT), "--sources", "claude"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_shrink.returncode == 0, res_shrink.stderr
        assert mirrored_claude.read_text(encoding="utf-8") == shrunk_text
        preserved_texts_after_shrink = [
            p.read_text(encoding="utf-8") for p in (mirror_dir / "_preserved").rglob("sess1.jsonl")
        ]
        assert rewritten_same in preserved_texts_after_shrink

        # 5. Codex .jsonl -> .jsonl.zst rotation in BOTH sessions/ and archived_sessions/
        codex_uuid = "0199aaaa-bbbb-7ccc-8ddd-eeeeeeeeeeee"
        active_rel = PurePath(f"sessions/2026/12/rollout-2026-12-16-{codex_uuid}.jsonl")
        arch_rel = PurePath(f"archived_sessions/rollout-2026-12-16-{codex_uuid}.jsonl.zst")
        (codex / active_rel).write_text('{"line":1}\n', encoding="utf-8")
        r_c1 = subprocess.run(
            ["bash", str(SCRIPT), "--sources", "codex"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_c1.returncode == 0, r_c1.stderr
        assert (mirror_dir / "codex" / active_rel).is_file()

        # 5a. Upstream moves active .jsonl -> archived .jsonl.zst
        (codex / active_rel).unlink()
        (codex / arch_rel).write_bytes(b"full-compressed-rollout")
        r_c2 = subprocess.run(
            ["bash", str(SCRIPT), "--sources", "codex"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_c2.returncode == 0, r_c2.stderr
        assert not (mirror_dir / "codex" / active_rel).exists()
        assert (mirror_dir / "codex" / arch_rel).read_bytes() == b"full-compressed-rollout"
        preserved_codex = list((mirror_dir / "_preserved").rglob(f"*{codex_uuid}.jsonl"))
        assert len(preserved_codex) == 1
        assert preserved_codex[0].read_text(encoding="utf-8") == '{"line":1}\n'

        # 5b. In-place compression inside archived_sessions/ (.jsonl -> .jsonl.zst)
        codex_uuid2 = "0199aaaa-bbbb-7ccc-8ddd-ffffffffffff"
        arch_raw = PurePath(f"archived_sessions/rollout-2026-12-16-{codex_uuid2}.jsonl")
        arch_zst = PurePath(f"archived_sessions/rollout-2026-12-16-{codex_uuid2}.jsonl.zst")
        (codex / arch_raw).write_text('{"archived":1}\n', encoding="utf-8")
        r_c3 = subprocess.run(
            ["bash", str(SCRIPT), "--sources", "codex"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_c3.returncode == 0, r_c3.stderr
        assert (mirror_dir / "codex" / arch_raw).is_file()
        (codex / arch_raw).unlink()
        (codex / arch_zst).write_bytes(b"archived-compressed-rollout")
        r_c4 = subprocess.run(
            ["bash", str(SCRIPT), "--sources", "codex"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_c4.returncode == 0, r_c4.stderr
        assert not (mirror_dir / "codex" / arch_raw).exists()
        assert (mirror_dir / "codex" / arch_zst).read_bytes() == b"archived-compressed-rollout"
        preserved_arch = list((mirror_dir / "_preserved").rglob(f"*{codex_uuid2}.jsonl"))
        assert len(preserved_arch) == 1
        assert preserved_arch[0].read_text(encoding="utf-8") == '{"archived":1}\n'

        # 6. OpenCode legacy plain-file upgrade must preserve old opencode.db before symlinking
        legacy_mirror = tmp_path / "legacy_mirror"
        (legacy_mirror / "opencode").mkdir(parents=True)
        legacy_db = legacy_mirror / "opencode" / "opencode.db"
        with sqlite3.connect(legacy_db) as lc:
            lc.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
            lc.execute("INSERT INTO sessions VALUES ('legacy-only')")
            lc.commit()
        env_legacy = dict(env, L0_MIRROR_DIR=str(legacy_mirror))
        r_leg = subprocess.run(
            ["bash", str(SCRIPT), "--sources", "opencode"],
            env=env_legacy,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_leg.returncode == 0, r_leg.stderr
        assert legacy_db.is_symlink()
        legacy_snaps = list((legacy_mirror / "opencode" / "snapshots").glob("opencode-legacy-*.db"))
        assert len(legacy_snaps) == 1
        with sqlite3.connect(legacy_snaps[0]) as lchk:
            assert lchk.execute("SELECT id FROM sessions").fetchall() == [("legacy-only",)]

        # 7. Append-only deletion invariant for Claude: deleting source keeps mirrored copy
        claude_file.unlink()
        res_del = subprocess.run(
            ["bash", str(SCRIPT), "--sources", "claude"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_del.returncode == 0, res_del.stderr
        assert mirrored_claude.is_file()
    finally:
        writer_conn.close()
