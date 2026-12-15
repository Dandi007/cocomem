"""The cocomem command line."""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from cocomem import __version__, ops
from cocomem.paths import Paths, PermissionsError, get_paths
from cocomem.settings import (
    ExcludeSpec,
    Settings,
    SettingsError,
    Source,
    exclude_path,
    expand,
    is_set_up,
    is_supervised,
    load_settings,
    save_settings,
)

if TYPE_CHECKING:
    from cocomem.daemon import protocol

# The agents cocomem knows; the settings admit only these.
AGENT_HELP = "claude-code, codex, gemini-cli, opencode, cursor or antigravity."

app = typer.Typer(
    name="cocomem",
    help="Search the session history of your coding agents.",
    no_args_is_help=True,
    add_completion=False,
)
sources_app = typer.Typer(help="Which session folders are indexed.", no_args_is_help=True)
exclude_app = typer.Typer(help="Sessions that are not indexed.", no_args_is_help=True)
daemon_app = typer.Typer(help="The background indexer.", no_args_is_help=True)
hook_app = typer.Typer(help="Commands for agent hooks.", hidden=True, no_args_is_help=True)
app.add_typer(sources_app, name="sources")
app.add_typer(exclude_app, name="exclude")
app.add_typer(daemon_app, name="daemon")
app.add_typer(hook_app, name="hook")


# --- helpers -----------------------------------------------------------------------------


def _paths() -> Paths:
    paths = get_paths()
    try:
        paths.ensure()
    except PermissionsError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(ops.EXIT_ERROR) from None
    return paths


def _finish(outcome: ops.Outcome) -> None:
    for note in outcome.notes:
        typer.echo(note, err=True)
    if outcome.text:
        typer.echo(outcome.text, err=outcome.code != ops.EXIT_OK)
    for advice in outcome.advice:
        typer.echo(advice, err=True)
    if outcome.code != ops.EXIT_OK:
        raise typer.Exit(outcome.code)


def _settings(paths: Paths) -> Settings:
    try:
        return load_settings(paths)
    except SettingsError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(ops.EXIT_USAGE) from None


def _csv(value: str | None) -> list[str] | None:
    return [v.strip() for v in value.split(",") if v.strip()] if value else None


# --- read commands -----------------------------------------------------------------------

ProjectOpt = Annotated[
    str | None, typer.Option("--project", help="A project id or name. Default: this directory's.")
]
AllOpt = Annotated[bool, typer.Option("--all", help="Every project.")]
SourceOpt = Annotated[str | None, typer.Option("--source", help="One source by name.")]
JsonOpt = Annotated[bool, typer.Option("--json", help="Print JSON.")]
KindOpt = Annotated[
    str | None, typer.Option("--kind", help="Event kinds, comma-separated. See `cocomem describe`.")
]


@app.command()
def search(
    query: Annotated[
        list[str] | None,
        typer.Argument(help="Words that must all match. With --instructions: topic words."),
    ] = None,
    project: ProjectOpt = None,
    all_projects: AllOpt = False,
    kind: KindOpt = None,
    since: Annotated[str | None, typer.Option(help="For example 7d, 12h, 2026-11-01.")] = None,
    until: Annotated[str | None, typer.Option(help="A date or a time.")] = None,
    session: Annotated[str | None, typer.Option(help="One session, by id prefix.")] = None,
    from_seq: Annotated[
        int | None, typer.Option("--from", help="First record number. Needs --session.")
    ] = None,
    to_seq: Annotated[
        int | None, typer.Option("--to", help="Last record number. Needs --session.")
    ] = None,
    source: SourceOpt = None,
    file: Annotated[str | None, typer.Option(help="Only turns that touched this file.")] = None,
    tool: Annotated[str | None, typer.Option(help="Only events of this tool.")] = None,
    sort: Annotated[
        str,
        typer.Option(
            help="rank: the best 1,000 matches, best first. newest or oldest: every match, "
            "in time order."
        ),
    ] = "rank",
    count: Annotated[
        bool, typer.Option("--count", help="Print the exact number of matches, and no hits.")
    ] = False,
    count_by: Annotated[
        str | None,
        typer.Option("--by", help="With --count: count per session, kind, day or project."),
    ] = None,
    limit: Annotated[
        int | None,
        typer.Option(
            "-n",
            "--limit",
            min=1,
            max=1000,
            help="Hits to print (default 10), or groups with --count --by (default 20).",
        ),
    ] = None,
    offset: Annotated[int, typer.Option(min=0)] = 0,
    fts: Annotated[bool, typer.Option("--fts", help="Pass the query to FTS5 unchanged.")] = False,
    listing: Annotated[
        bool,
        typer.Option(
            "--list",
            help="Every match, not the best 1,000: one short line each, oldest first "
            "(--sort newest: newest first). Page with --offset.",
        ),
    ] = False,
    max_chars: Annotated[
        int | None,
        typer.Option(
            "--max-chars",
            min=1,
            help="With --list or --instructions: stop after about this much output "
            "(24000; 4000 with --instructions).",
        ),
    ] = None,
    instructions: Annotated[
        bool,
        typer.Option(
            "--instructions",
            help="List the user's prompts worded as standing rules, found by English markers "
            "(always, never, prefer, from now on, remember, every time, by default and the "
            "like): words given are a topic, the prompts that match them best come first, the "
            "rest follow newest first, one short line each, in short pages.",
        ),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Find events in past sessions. Prints snippets with their addresses, or a count."""
    _finish(
        ops.search(
            " ".join(query or []),
            project=project,
            all_projects=all_projects,
            source=source,
            kinds=_csv(kind),
            since=since,
            until=until,
            session=session,
            from_seq=from_seq,
            to_seq=to_seq,
            file=file,
            tool=tool,
            limit=limit,
            offset=offset,
            sort=sort,
            count=count,
            count_by=count_by,
            fts_syntax=fts,
            listing=listing,
            max_chars=max_chars,
            instructions=instructions,
            as_json=as_json,
            paths=_paths(),
        )
    )


@app.command()
def read(
    session: Annotated[str, typer.Argument(help="<session> or <session>:<seq>.")],
    around: Annotated[int | None, typer.Option(help="Records on each side of <seq>.")] = None,
    turn: Annotated[int | None, typer.Option(help="One whole turn.")] = None,
    from_seq: Annotated[int | None, typer.Option("--from", help="First record.")] = None,
    to_seq: Annotated[int | None, typer.Option("--to", help="Last record.")] = None,
    turns_from: Annotated[
        int | None,
        typer.Option("--turns-from", help="With only a session: list turns from this one on."),
    ] = None,
    kind: KindOpt = None,
    source: SourceOpt = None,
    max_chars: Annotated[int, typer.Option(help="Stop after about this much output.")] = 8000,
    event_chars: Annotated[int, typer.Option(help="Cut each event at this length.")] = 2000,
    raw: Annotated[bool, typer.Option("--raw", help="The original log lines, redacted.")] = False,
    as_json: JsonOpt = False,
) -> None:
    """Read records of a session, verbatim. With only a session, list its turns."""
    _finish(
        ops.read(
            session,
            source=source,
            around=around,
            turn=turn,
            from_seq=from_seq,
            to_seq=to_seq,
            turns_from=turns_from,
            kinds=_csv(kind),
            max_chars=max_chars,
            event_chars=event_chars,
            raw=raw,
            as_json=as_json,
            paths=_paths(),
        )
    )


@app.command()
def sessions(
    project: ProjectOpt = None,
    all_projects: AllOpt = False,
    since: Annotated[str | None, typer.Option()] = None,
    until: Annotated[str | None, typer.Option()] = None,
    branch: Annotated[str | None, typer.Option()] = None,
    file: Annotated[str | None, typer.Option(help="Sessions that touched this file.")] = None,
    agent: Annotated[str | None, typer.Option(help=AGENT_HELP)] = None,
    started_by: Annotated[
        str | None,
        typer.Option(help="user or agent: who started the session, when the log says."),
    ] = None,
    source: SourceOpt = None,
    subagents: Annotated[bool, typer.Option("--subagents", help="Include subagents.")] = False,
    limit: Annotated[int, typer.Option("-n", "--limit", min=1)] = 20,
    as_json: JsonOpt = False,
) -> None:
    """List past sessions, newest first."""
    _finish(
        ops.sessions(
            project=project,
            all_projects=all_projects,
            source=source,
            since=since,
            until=until,
            branch=branch,
            file=file,
            agent=agent,
            started_by=started_by,
            include_subagents=subagents,
            limit=limit,
            as_json=as_json,
            paths=_paths(),
        )
    )


@app.command()
def query(
    sql: Annotated[str, typer.Argument(help="One SELECT statement.")],
    limit: Annotated[int, typer.Option(min=1)] = 200,
    as_json: JsonOpt = False,
) -> None:
    """Run read-only SQL over the index. See `cocomem describe` for the schema."""
    _finish(ops.query(sql, limit=limit, as_json=as_json, paths=_paths()))


@app.command()
def describe() -> None:
    """Print the schema of the index, the event kinds, and example queries."""
    _finish(ops.describe())


@app.command()
def brief(
    project: ProjectOpt = None,
    hook: Annotated[
        bool, typer.Option("--hook", help="Short form for a session-start hook.")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Recent sessions, unfinished work, edited files, and commands of a project."""
    if hook:
        _hook_output(lambda: ops.brief(project=project, hook=True, paths=get_paths()))
        return
    _finish(ops.brief(project=project, as_json=as_json, paths=_paths()))


def _hook_output(run: Callable[[], ops.Outcome]) -> None:
    """A hook must never block or break an agent session: print nothing on any failure."""
    try:
        if not is_set_up(get_paths()):
            return
        outcome = run()
        if outcome.code == ops.EXIT_OK and outcome.text:
            typer.echo(outcome.text)
    except Exception:  # noqa: BLE001 - the one place where every failure is silent, by contract
        return


@hook_app.command("post-compact")
def hook_post_compact() -> None:
    """Printed after a context compaction."""

    def run() -> ops.Outcome:
        return ops.Outcome(
            text="Earlier turns of this session are still readable. "
            "Run `cocomem sessions -n 3` to find this session, then `cocomem read <session>`."
        )

    _hook_output(run)


# --- setup -------------------------------------------------------------------------------


@app.command()
def init(
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Take every default; ask nothing.")
    ] = False,
) -> None:
    """Choose which agent session folders to index, and start indexing."""
    from cocomem import discovery

    paths = _paths()
    interactive = sys.stdin.isatty() and sys.stdout.isatty() and not yes
    found = discovery.discover()
    current: Settings | None = None
    if is_set_up(paths):
        current = _settings(paths)

    typer.echo("Agent sessions found on this machine:")
    for f in found:
        typer.echo(f"  [x] {f.agent:<12} {f.root:<44} {f.n_sessions:>6,} sessions")
        if f.note:
            typer.echo(f"      {f.note}")
    if not found and not (current and current.sources):
        typer.echo("\nNo sessions of a supported agent were found. Nothing to index.", err=True)
        raise typer.Exit(ops.EXIT_ERROR)

    # A source that is set up already is found again by its real path, however its root is
    # written. The others are new: each gets a name that no source has.
    sources: list[Source] = list(current.sources) if current else []
    set_up: dict[str, Source] = {}  # found root -> the source that has it
    for f in found:
        real = f.source().real_root()
        same = [s for s in sources if s.real_root() == real]
        if same:
            set_up[f.root] = next((s for s in same if s.enabled), same[0])
    enabled_before = {root for root, s in set_up.items() if s.enabled}
    if interactive:
        import questionary

        picked = questionary.checkbox(
            "Which sources should cocomem index?",
            choices=[
                questionary.Choice(
                    f"{f.agent}  {f.root}  ({f.n_sessions:,} sessions)",
                    value=f.root,
                    checked=(f.root in enabled_before) if current else True,
                )
                for f in found
            ],
        ).ask()
        if picked is None:
            raise typer.Exit(ops.EXIT_ERROR)
        selected = set(picked)
    else:
        selected = enabled_before if current else {f.root for f in found}

    names = {s.name for s in sources}
    for f in found:
        source = set_up.get(f.root)
        if source is None:
            source = f.source()
            source.name = _free_name(source.name, names)
            names.add(source.name)
            sources.append(source)
        source.enabled = f.root in selected

    settings = current or Settings()
    settings.sources = sources
    try:
        save_settings(paths, settings)
    except SettingsError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(ops.EXIT_USAGE) from None

    typer.echo(
        "\nThe index follows these folders: when an agent deletes a session, "
        "cocomem forgets it too."
    )
    duplicates = discovery.duplicate_session_ids(settings.enabled_specs())
    if duplicates:
        typer.echo(
            f"note: {len(duplicates)} sessions are in more than one source and will be indexed "
            "once for each. Disable one with: cocomem sources disable <name>",
            err=True,
        )

    if interactive:
        import questionary

        if questionary.confirm(
            "Set up agent integrations (skill, hooks, MCP)?", default=True
        ).ask():
            _install_agents(settings)
        if questionary.confirm("Run cocomem in the background at login?", default=True).ask():
            _daemon_install(paths)  # a failure is reported, and indexing goes on without it

    _wait_until_live(paths)
    typer.echo('\nTry:  cocomem search "<something you worked on>"')


def _free_name(name: str, taken: set[str]) -> str:
    """The name, or the name with a number, that no source has yet."""
    candidate, n = name, 2
    while candidate in taken:
        candidate = f"{name[:29]}-{n}"
        n += 1
    return candidate


def _failure_text(status: protocol.StatusOk) -> str:
    """Why the live update stopped. The daemon puts the reason first among its errors."""
    return status.errors[0] if status.errors else "see the daemon log"


def _wait_until_live(paths: Paths) -> None:
    from cocomem.daemon import client, protocol

    typer.echo("Indexing…")
    started = time.monotonic()
    last = ""
    while True:
        try:
            status = client.status(paths)
        except (client.DaemonError, OSError) as e:
            typer.echo(f"The daemon did not start: {e}", err=True)
            raise typer.Exit(ops.EXIT_ERROR) from None
        n_sessions = status.counts.get("sessions", 0)
        n_events = status.counts.get("events", 0)
        line = f"  {n_sessions:,} sessions, {n_events:,} events"
        if status.phase == protocol.PHASE_FAILED:
            typer.echo(f"Indexing stopped with an error: {_failure_text(status)}", err=True)
            raise typer.Exit(ops.EXIT_ERROR)
        if status.phase == protocol.PHASE_LIVE:
            typer.echo(f"{line} in {time.monotonic() - started:.0f} s.")
            for name, problem in ((s.name, s.error) for s in status.sources if s.error):
                typer.echo(f"  warning: source {name}: {problem}", err=True)
            return
        if line != last and sys.stdout.isatty():
            typer.echo(line + "\r", nl=False)
            last = line
        time.sleep(0.5)


def _run_integration(action: Callable[[], list[str]], nothing: str) -> bool:
    """Install or uninstall into one place, and print what was done. False when it failed."""
    from cocomem.integrations import IntegrationError

    try:
        done = action()
    except (IntegrationError, OSError) as e:
        typer.echo(str(e), err=True)
        return False
    for line in done or [nothing]:
        typer.echo(line)
    return True


def _install_agents(settings: Settings) -> None:
    from cocomem import integrations

    for target in integrations.targets(settings):
        _run_integration(target.install, f"{target.agent} is set up in {target.folder} already")


@app.command()
def install(
    agent: Annotated[str, typer.Argument(help=AGENT_HELP)],
    profile: Annotated[
        list[Path] | None,
        typer.Option(
            help="The agent's configuration folder: a Claude Code profile, the Codex home, "
            "the Gemini home (Gemini CLI, Antigravity), the opencode configuration folder, or "
            "the Cursor home. Repeatable."
        ),
    ] = None,
) -> None:
    """Add the cocomem skill, hooks or MCP entry to an agent's configuration."""
    _install_or_uninstall(agent, profile, install=True)


@app.command()
def uninstall(
    agent: Annotated[str, typer.Argument(help=AGENT_HELP)],
    profile: Annotated[list[Path] | None, typer.Option(help="Repeatable.")] = None,
) -> None:
    """Remove what `cocomem install` added."""
    _install_or_uninstall(agent, profile, install=False)


def _install_or_uninstall(agent: str, profiles: list[Path] | None, *, install: bool) -> None:
    from cocomem import integrations

    paths = _paths()
    if agent not in integrations.AGENTS:
        typer.echo(f"The agent must be one of: {', '.join(integrations.AGENTS)}.", err=True)
        raise typer.Exit(ops.EXIT_USAGE)
    targets = [integrations.Target(agent, expand(str(p))) for p in profiles or []]
    if not targets:
        targets = integrations.targets(_settings(paths), agent)
    if not targets:
        typer.echo(f"No {agent} source is enabled. Give --profile <folder>.", err=True)
        raise typer.Exit(ops.EXIT_USAGE)
    ok = True
    for target in targets:
        action = target.install if install else target.uninstall
        ok = _run_integration(action, f"nothing to do in {target.folder}") and ok
    if not ok:
        raise typer.Exit(ops.EXIT_ERROR)


# --- sources and exclusions --------------------------------------------------------------


@sources_app.command("list")
def sources_list() -> None:
    """Show the sources."""
    settings = _settings(_paths())
    for s in settings.sources:
        state = "enabled " if s.enabled else "disabled"
        typer.echo(f"{s.name:<24} {s.agent:<12} {state} {s.root}")


@sources_app.command("add")
def sources_add(
    name: Annotated[str, typer.Argument(help="A short name.")],
    agent: Annotated[str, typer.Argument(help=AGENT_HELP)],
    root: Annotated[
        str,
        typer.Argument(
            help="Where the agent keeps its sessions: a Claude Code profile's projects folder, "
            "the Codex home, the Gemini CLI tmp folder, an Antigravity data folder, or the "
            "database of opencode or Cursor."
        ),
    ],
) -> None:
    """Add a source."""
    paths = _paths()
    settings = _settings(paths)
    # The daemon runs in another directory, so a relative root is made absolute here.
    root = root if root.startswith("~") else str(expand(root))
    settings.sources.append(Source(name=name, agent=agent, root=root))
    _save(paths, settings)


@sources_app.command("remove")
def sources_remove(name: str) -> None:
    """Remove a source. Its sessions leave the index."""
    paths = _paths()
    settings = _settings(paths)
    _find_source(settings, name)
    settings.sources = [s for s in settings.sources if s.name != name]
    _save(paths, settings)


@sources_app.command("enable")
def sources_enable(name: str) -> None:
    """Index a source again."""
    paths = _paths()
    settings = _settings(paths)
    _find_source(settings, name).enabled = True
    _save(paths, settings)


@sources_app.command("disable")
def sources_disable(name: str) -> None:
    """Stop indexing a source. Its sessions leave the index."""
    paths = _paths()
    settings = _settings(paths)
    _find_source(settings, name).enabled = False
    _save(paths, settings)


def _find_source(settings: Settings, name: str) -> Source:
    for s in settings.sources:
        if s.name == name:
            return s
    typer.echo(f"There is no source named {name!r}.", err=True)
    raise typer.Exit(ops.EXIT_USAGE)


def _save(paths: Paths, settings: Settings) -> None:
    try:
        save_settings(paths, settings)
    except SettingsError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(ops.EXIT_USAGE) from None
    typer.echo("Saved. The index updates on the next cocomem command.")


_EXCLUDE_KINDS = ("path", "project", "session")


def _exclude_edit(kind: str, value: str, *, add: bool) -> None:
    if kind not in _EXCLUDE_KINDS:
        typer.echo("The kind must be path, project or session.", err=True)
        raise typer.Exit(ops.EXIT_USAGE)
    paths = _paths()
    settings = _settings(paths)
    if kind == "path":
        try:
            value = exclude_path(value)
        except SettingsError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(ops.EXIT_USAGE) from None
    ex = settings.exclude
    values = {"path": list(ex.paths), "project": list(ex.projects), "session": list(ex.sessions)}
    if add and value not in values[kind]:
        values[kind].append(value)
    if not add:
        if value not in values[kind]:
            typer.echo(f"{value!r} is not excluded.", err=True)
            raise typer.Exit(ops.EXIT_USAGE)
        values[kind].remove(value)
    settings.exclude = ExcludeSpec(
        paths=tuple(values["path"]),
        projects=tuple(values["project"]),
        sessions=tuple(values["session"]),
    )
    _save(paths, settings)


@exclude_app.command("add")
def exclude_add(
    kind: Annotated[str, typer.Argument(help="path, project or session.")],
    value: Annotated[
        str,
        typer.Argument(
            help="A working directory or a glob of it (absolute, or from ~), "
            "a project id, or a session id."
        ),
    ],
) -> None:
    """Stop indexing some sessions. The session files are not touched."""
    _exclude_edit(kind, value, add=True)


@exclude_app.command("remove")
def exclude_remove(kind: str, value: str) -> None:
    """Index them again."""
    _exclude_edit(kind, value, add=False)


@exclude_app.command("list")
def exclude_list() -> None:
    """Show the exclusions."""
    ex = _settings(_paths()).exclude
    for kind, values in (("path", ex.paths), ("project", ex.projects), ("session", ex.sessions)):
        for value in values:
            typer.echo(f"{kind:<8} {value}")


# --- daemon and maintenance --------------------------------------------------------------


@app.command()
def status() -> None:
    """Show the daemon, the sources, and what is indexed."""
    from cocomem import discovery
    from cocomem.daemon import client, protocol

    paths = _paths()
    settings = _settings(paths)
    try:
        st = client.status(paths)
    except (client.DaemonError, OSError) as e:
        typer.echo(f"The daemon is not reachable: {e}", err=True)
        raise typer.Exit(ops.EXIT_ERROR) from None
    typer.echo(f"daemon: {st.phase}" + (" (login service)" if is_supervised(settings) else ""))
    for s in st.sources:
        typer.echo(
            f"  {s.name:<24} {s.agent:<12} {s.root}" + (f"  ERROR: {s.error}" if s.error else "")
        )
    typer.echo("indexed: " + ", ".join(f"{n:,} {t}" for t, n in st.counts.items()))
    duplicates = discovery.duplicate_session_ids(settings.enabled_specs())
    if duplicates:
        typer.echo(f"note: {len(duplicates)} session ids are in more than one source.")
    for line in st.errors[-10:]:
        typer.echo(f"  failed: {line}")
    if st.phase == protocol.PHASE_FAILED:
        typer.echo(
            f"problem: the index is no longer updated: {_failure_text(st)}. "
            "Run: cocomem daemon restart",
            err=True,
        )
        raise typer.Exit(ops.EXIT_ERROR)


@app.command()
def reindex() -> None:
    """Throw the index away and build it again from the session files."""
    from cocomem.daemon import client

    paths = _paths()
    _settings(paths)
    try:
        client.request_rebuild(paths)
    except (client.DaemonError, OSError) as e:
        typer.echo(f"Reindex failed: {e}", err=True)
        raise typer.Exit(ops.EXIT_ERROR) from None
    _wait_until_live(paths)


@app.command()
def doctor(
    file: Annotated[
        Path | None, typer.Option(help="Parse one session file and show what it would give.")
    ] = None,
    agent: Annotated[
        str,
        typer.Option(
            help="The agent of --file. For opencode and Cursor, --file is <database>#<session id>."
        ),
    ] = "claude-code",
) -> None:
    """Check the setup and report problems."""
    from cocomem import doctor as doctor_mod

    if file is not None:
        try:
            typer.echo(doctor_mod.inspect_file(file, agent))
        except doctor_mod.InspectError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(ops.EXIT_USAGE) from None
        return
    ok, text = doctor_mod.run_checks(get_paths())
    typer.echo(text)
    if not ok:
        raise typer.Exit(ops.EXIT_ERROR)


@daemon_app.command("status")
def daemon_status() -> None:
    """Whether the daemon runs, and its phase."""
    status()


@daemon_app.command("stop")
def daemon_stop() -> None:
    """Stop the daemon. It starts again on the next cocomem command."""
    from cocomem.daemon import client

    paths = _paths()
    settings = _settings(paths)
    if is_supervised(settings):
        typer.echo(
            "The daemon runs as a login service, which would start it again. "
            "Use `cocomem daemon restart`, or `cocomem daemon uninstall` to remove the service.",
            err=True,
        )
        raise typer.Exit(ops.EXIT_USAGE)
    try:
        stopped = client.stop_running_daemon(paths)
    except (client.DaemonError, OSError) as e:
        typer.echo(f"The daemon could not be stopped: {e}", err=True)
        raise typer.Exit(ops.EXIT_ERROR) from None
    typer.echo("Stopped." if stopped else "The daemon was not running.")


@daemon_app.command("restart")
def daemon_restart() -> None:
    """Stop the daemon and start it again."""
    from cocomem.daemon import client

    paths = _paths()
    _settings(paths)
    try:
        client.restart_daemon(paths)
    except (client.DaemonError, OSError) as e:
        typer.echo(f"Restart failed: {e}", err=True)
        raise typer.Exit(ops.EXIT_ERROR) from None
    typer.echo("Restarted.")


def _daemon_install(paths: Paths) -> bool:
    """Set up the login service, and print what was done. False when it failed."""
    from cocomem.daemon import client, service

    try:
        done = service.install_service(paths)
    except (service.ServiceError, client.DaemonError, OSError) as e:
        typer.echo(f"Could not install the login service: {e}", err=True)
        return False
    for line in done:
        typer.echo(f"  {line}")
    return True


@daemon_app.command("install")
def daemon_install() -> None:
    """Run the daemon at login, as a launchd agent or a systemd user service."""
    paths = _paths()
    _settings(paths)
    if not _daemon_install(paths):
        raise typer.Exit(ops.EXIT_ERROR)


@daemon_app.command("uninstall")
def daemon_uninstall() -> None:
    """Remove the login service."""
    from cocomem.daemon import client, service

    paths = _paths()
    _settings(paths)
    try:
        done = service.uninstall_service(paths)
    except (service.ServiceError, client.DaemonError, OSError) as e:
        typer.echo(f"Could not remove the login service: {e}", err=True)
        raise typer.Exit(ops.EXIT_ERROR) from None
    for line in done:
        typer.echo(line)


@app.command("run-daemon", hidden=True)
def run_daemon_command() -> None:
    """Run the daemon in the foreground. Started by the client or a login service."""
    from cocomem.daemon.server import run_daemon

    run_daemon()


@app.command()
def mcp() -> None:
    """Run the MCP server on stdio."""
    from cocomem import mcp_server

    asyncio.run(mcp_server.serve())


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)
