"""`cocomem doctor`: check the setup and say what is wrong."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections import Counter
from collections.abc import Callable
from pathlib import Path, PurePath

from cocomem import adapters, discovery, ingest, integrations, schema
from cocomem.adapters import all_adapters, antigravity, base
from cocomem.adapters.base import Adapter
from cocomem.paths import Paths
from cocomem.settings import ExcludeSpec, Settings, SettingsError, SourceSpec, load_settings

Report = Callable[[str], None]  # adds one line to the report


class InspectError(Exception):
    """``doctor --file`` cannot show the file. The message is for the user."""


def run_checks(paths: Paths) -> tuple[bool, str]:
    """All checks. Returns (no problem found, report text)."""
    lines: list[str] = []
    ok = True

    def good(text: str) -> None:
        lines.append(f"ok       {text}")

    def warn(text: str) -> None:
        lines.append(f"warning  {text}")

    def bad(text: str) -> None:
        nonlocal ok
        ok = False
        lines.append(f"problem  {text}")

    try:
        settings = load_settings(paths)
    except SettingsError as e:
        bad(str(e))
        return ok, "\n".join(lines)
    good(f"settings: {paths.settings}")

    try:
        mode = stat.S_IMODE(paths.home.stat().st_mode)
        if mode & 0o077:
            bad(f"{paths.home} is open to other users (mode {mode:o}); it should be 700")
        else:
            good(f"{paths.home} is private")
    except OSError as e:
        bad(f"{paths.home}: {e}")

    specs = settings.enabled_specs()
    if not specs:
        bad("no source is enabled; run: cocomem init")
    for spec in specs:
        adapter = all_adapters()[spec.agent]  # the settings admit only known agents
        if isinstance(adapter, base.DatabaseAdapter):
            if not Path(spec.root).is_file():
                bad(f"source {spec.name}: {spec.root} is not a file")
                continue
        elif not Path(spec.root).is_dir():
            bad(f"source {spec.name}: {spec.root} is not a directory")
            continue
        if isinstance(adapter, base.DatabaseAdapter):
            try:
                n = len(adapter.list_sessions(Path(spec.root)))
            except Exception as e:  # noqa: BLE001 - whatever the database gives, report it
                bad(f"source {spec.name}: {spec.root} cannot be read: {type(e).__name__}: {e}")
                continue
        else:
            n = len(discovery.session_ids(adapter, Path(spec.root)))
        good(f"source {spec.name}: {n:,} sessions in {spec.root}")
        several = discovery.sessions_with_several_files(spec)
        odd = {sid: files for sid, files in several.items() if not _is_known_pair(files)}
        if odd:
            warn(
                f"source {spec.name}: {len(odd)} session ids have more than one file; "
                f"only the preferred file is indexed (for example {next(iter(odd.values()))})"
            )
    duplicates = discovery.duplicate_session_ids(specs)
    if duplicates:
        sid, names = next(iter(duplicates.items()))
        warn(
            f"{len(duplicates)} session ids are in more than one source and are indexed once "
            f"for each (for example {sid[:8]} in {', '.join(names)}); "
            "disable one with: cocomem sources disable <name>"
        )

    _check_daemon(paths, good, warn, bad)
    _check_store(paths, good, warn, bad)
    _check_integrations(settings, good, warn)
    return ok, "\n".join(lines)


def _is_known_pair(files: list[str]) -> bool:
    """Two forms of one session: plain and compressed, active and archived, or the two
    transcripts Antigravity writes for every conversation."""
    paths = [PurePath(f) for f in files]
    if len({path.name.removesuffix(".zst") for path in paths}) == 1:
        return True
    return len({path.parent for path in paths}) == 1 and all(
        path.name in antigravity.TRANSCRIPTS for path in paths
    )


def _check_daemon(paths: Paths, good: Report, warn: Report, bad: Report) -> None:
    if os.environ.get("COCOMEM_NO_DAEMON") == "1":
        warn("COCOMEM_NO_DAEMON=1: the daemon is not contacted")
        return
    from cocomem.daemon import client, protocol

    try:
        status = client.status(paths)
    except (client.DaemonError, OSError) as e:
        bad(f"the daemon is not reachable: {e} (log: {paths.daemon_log})")
        return
    if status.phase == protocol.PHASE_FAILED:
        reason = status.errors[0] if status.errors else "see the log"
        bad(
            f"the daemon no longer updates the index: {reason} (log: {paths.daemon_log}); "
            "run: cocomem daemon restart"
        )
    else:
        good(f"daemon: {status.phase}")
    for source in status.sources:
        if source.error:
            bad(f"source {source.name}: {source.error}")
    for line in status.errors[-5:]:
        warn(f"failed to index: {line}")


def _check_store(paths: Paths, good: Report, warn: Report, bad: Report) -> None:
    if not paths.store_db.exists():
        bad("the index does not exist yet")
        return
    try:
        conn = sqlite3.connect(f"file:{paths.store_db}?mode=ro", uri=True)
        try:
            meta = schema.read_meta(conn)
            if meta.get("schema_version") != str(schema.SCHEMA_VERSION):
                warn("the index is being rebuilt")
                return
            existing = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            if any(t.name not in existing for t in schema.TABLES):
                warn("the index is being built")
                return
            counts = {
                t.name: conn.execute(f"SELECT count(*) FROM {t.name}").fetchone()[0]
                for t in schema.TABLES
            }
            good("index: " + ", ".join(f"{n:,} {name}" for name, n in counts.items()))
            unknown, bad_lines = conn.execute(
                "SELECT coalesce(sum(n_unknown_records), 0), coalesce(sum(n_bad_lines), 0) "
                "FROM sessions"
            ).fetchone()
            if unknown:
                row = conn.execute(
                    "SELECT agent, raw_path FROM sessions ORDER BY n_unknown_records DESC LIMIT 1"
                ).fetchone()
                warn(
                    f"{unknown:,} records have a type cocomem does not know; the agent's format "
                    "may have changed. Inspect one with: "
                    f"cocomem doctor --agent {row[0]} --file '{row[1]}'"
                )
            if bad_lines:
                warn(f"{bad_lines:,} lines in session files are not JSON objects")
        finally:
            conn.close()
    except sqlite3.DatabaseError as e:
        bad(f"the index cannot be read: {e}")


def _check_integrations(settings: Settings, good: Report, warn: Report) -> None:
    for target in integrations.targets(settings):
        if target.is_installed():
            good(f"{target.agent} integration installed in {target.folder}")
        else:
            warn(
                f"no {target.agent} integration in {target.folder}; "
                f"run: cocomem install {target.agent}"
            )


def _relative_to_source(adapter: Adapter, path: Path) -> PurePath | None:
    """The path as the adapter sees it under a source root: the shortest tail it accepts."""
    parts = path.absolute().parts
    for n in range(1, len(parts)):
        rel = PurePath(*parts[-n:])
        if adapter.session_id(rel) is not None:
            return rel
    return None


def inspect_file(path: Path, agent: str) -> str:
    """Parse one session file and show its record types and the rows it would give.

    For an agent that keeps its sessions in a database, ``path`` is the database, ``#``
    and the session id. The rows are those the pipeline would write for the session, with
    no exclusion applied.
    """
    adapter = all_adapters().get(agent)
    if adapter is None:
        raise InspectError(f"The agent must be one of: {', '.join(all_adapters())}.")
    raw_path: str | None = None
    if isinstance(adapter, base.DatabaseAdapter):
        db_text, _, session_id = str(path).rpartition("#")
        if not db_text or not session_id:
            raise InspectError(
                f"{agent} keeps its sessions in a database: give --file <database>#<session id>."
            )
        path = Path(db_text)
        rel = PurePath(session_id)
        try:
            exported = adapter.export_session(path, session_id) if path.is_file() else None
        except Exception as e:  # noqa: BLE001 - whatever the database gives, it cannot be read
            raise InspectError(f"{path} cannot be read: {type(e).__name__}: {e}") from e
        if exported is None:
            raise InspectError(f"{path} has no {agent} session {session_id}.")
        data = exported
        raw_path = adapters.database_raw_path(path, session_id)
    else:
        file_rel = _relative_to_source(adapter, path)
        if file_rel is None:
            raise InspectError(f"{path} is not a {agent} session file.")
        rel = file_rel
        try:
            data = path.read_bytes()
        except OSError as e:
            raise InspectError(f"{path} cannot be read: {e.strerror or e}") from e
    try:
        text = adapter.decode(rel, data)
    except base.DecodeError as e:
        raise InspectError(f"{path} cannot be decoded: {e}") from e
    types: Counter[str] = Counter()
    for line in base.iter_lines(text):
        if line.obj is None:
            types["<blank line>" if line.blank else "<not a JSON object>"] += 1
            continue
        kind = str(line.obj.get("type"))
        for inner in ("payload", "data"):  # where Codex and opencode put a record's subtype
            value = line.obj.get(inner)
            if isinstance(value, dict) and value.get("type"):
                kind += f" / {value['type']}"
                break
        types[kind] += 1
    out = [raw_path or f"{path}", "", "record types:"]
    out += [f"  {n:>7,}  {t}" for t, n in types.most_common()]

    src = SourceSpec(name="doctor", agent=agent, root=str(path.parent))
    rows = ingest.session_rows(rel, path.absolute(), data, src, ExcludeSpec(), raw_path)
    if rows is None:
        return "\n".join([*out, "", "rows: none; the file holds no conversation"])
    kinds = Counter(e.kind for e in rows.events)
    session = rows.session
    out += [
        "",
        f"session {session.session_id}  project {session.project_id}",
        f"unknown record types: {session.n_unknown_records:,}   bad lines: {session.n_bad_lines:,}",
        "",
        "rows:",
        f"  {len(rows.events):>7,}  events  ("
        + ", ".join(f"{n} {k}" for k, n in kinds.most_common())
        + ")",
        f"  {len(rows.turns):>7,}  turns",
        f"  {len(rows.file_touches):>7,}  file_touches",
        f"  {len(rows.commands):>7,}  commands",
        f"  {len(rows.links):>7,}  links",
    ]
    return "\n".join(out)
