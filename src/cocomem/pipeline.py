"""The CocoIndex app that keeps ``store.db`` in step with the session files.

Run only by the daemon. One memoized component per session; each declares its rows into
six SQLite tables that the CocoIndex connector creates and maintains. A source is a folder
of session files, watched by CocoIndex, or an agent's database, polled here.
"""

from __future__ import annotations

import asyncio
import datetime
import importlib.metadata
import inspect
import logging
from collections import deque
from collections.abc import AsyncIterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, cast

import cocoindex as coco
from cocoindex.connectors import localfs
from cocoindex.connectors import sqlite as coco_sqlite
from cocoindex.resources.file import FilePathMatcher

from cocomem import adapters, ingest, schema
from cocomem.adapters.base import Adapter, DatabaseAdapter
from cocomem.daemon.protocol import PHASE_FAILED, PHASE_LIVE, PHASE_SCANNING
from cocomem.model import SessionRows
from cocomem.paths import Paths
from cocomem.settings import ExcludeSpec, Settings, SourceSpec

log = logging.getLogger("cocomem.pipeline")

STORE_DB = coco.ContextKey[coco_sqlite.ManagedConnection]("cocomem_store")
PARSE_POOL = coco.ContextKey[ThreadPoolExecutor]("cocomem_parse_pool")

# Parsing is CPU work under the GIL, so a few threads are as fast as many. A pool of its own
# keeps the default executor free for the daemon's request handlers and for file reads.
PARSE_THREADS = 4

# An active session appends a record every few seconds, sometimes several a second. A file is
# processed once it has been quiet for the debounce, and no later than the maximum wait after
# its first unprocessed change.
LIVE_DEBOUNCE = datetime.timedelta(milliseconds=300)
LIVE_DEBOUNCE_MAX_WAIT = datetime.timedelta(seconds=2)

# How many sessions are processed at once. Each holds its whole file in memory.
MAX_INFLIGHT_SESSIONS = 8

# How often the database of an agent that keeps its sessions in one is looked at. Only
# when its files changed are its sessions listed again.
DATABASE_POLL = datetime.timedelta(seconds=1)
# A database is listed again in full this often even when its files look unchanged.
DATABASE_RESCAN = datetime.timedelta(hours=1)
# After a listing, the next waits at least this many times as long as the listing took, so
# that listing a large database that its agent writes all the time (Cursor's, about 60 ms
# for 300 MB) takes at most about 5% of one core.
DATABASE_LISTING_SPACING = 20

SessionTables = tuple[coco_sqlite.TableTarget[Any], ...]


class CocoIndexTooOldError(RuntimeError):
    """The installed CocoIndex lacks something the pipeline needs."""


def check_cocoindex() -> None:
    """Raise when the installed CocoIndex is older than what the pipeline is written for."""
    missing: list[str] = []
    if not hasattr(coco_sqlite.TableTarget, "declare_fts_index"):
        missing.append("TableTarget.declare_fts_index of the SQLite connector")
    if "debounce" not in inspect.signature(localfs.walk_dir).parameters:
        missing.append("the debounce parameter of localfs.walk_dir")
    if missing:
        try:
            version = importlib.metadata.version("cocoindex")
        except importlib.metadata.PackageNotFoundError:
            version = "of an unknown version"
        raise CocoIndexTooOldError(
            f"The installed CocoIndex ({version}) is too old for cocomem: it has no "
            f"{' and no '.join(missing)}. Upgrade cocoindex."
        )


class _AdapterMatcher(FilePathMatcher):
    """Walk only the folders an adapter names, and admit only its session files."""

    def __init__(self, adapter: Adapter) -> None:
        self._adapter = adapter

    def is_dir_included(self, path: PurePath) -> bool:
        return self._adapter.is_dir_included(path)

    def is_file_included(self, path: PurePath) -> bool:
        return self._adapter.session_id(path) is not None


@dataclass
class _Session:
    """The files of one session, and what keeps the changes passed on for it in order."""

    files: dict[str, localfs.File] = field(default_factory=dict)  # by path under the root
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Changes that have updated ``files`` and have not finished passing the session on.
    in_flight: int = 0


class SessionFiles:
    """The files of one source, keyed by session id instead of by path.

    A CocoIndex ``LiveMapView``. It wraps the live feed of ``walk_dir`` and gives, for each
    session id, the session's preferred file. So a session that exists in two forms (Codex
    compresses and archives old sessions) is one component, and when one form goes away the
    same component runs again with the other. No row is deleted and none changes owner.

    The inner feed must report only files the adapter gives a session id: ``walk_dir`` with
    ``_AdapterMatcher`` does, in its scan and in its changes.
    """

    def __init__(self, inner: coco.LiveMapView[str, localfs.File], adapter: Adapter) -> None:
        self._inner = inner
        self._adapter = adapter
        self._sessions: dict[str, _Session] = {}

    def _session_id(self, rel: str) -> str:
        session_id = self._adapter.session_id(PurePath(rel))
        if session_id is None:
            raise RuntimeError(f"the file feed reported {rel!r}, which is not a session file")
        return session_id

    def _preferred(self, session: _Session) -> localfs.File:
        return session.files[
            min(session.files, key=lambda rel: self._adapter.preference(PurePath(rel)))
        ]

    def __aiter__(self) -> AsyncIterator[tuple[str, localfs.File]]:
        return self._scan()

    async def _scan(self) -> AsyncIterator[tuple[str, localfs.File]]:
        # Read the whole listing first, then give one file per session. The sessions are
        # replaced as a whole: ``walk_dir`` scans only while it applies no change.
        sessions: dict[str, _Session] = {}
        async for rel, file in self._inner:
            session_id = self._session_id(rel)
            if session_id not in sessions:
                sessions[session_id] = _Session()
            sessions[session_id].files[rel] = file
        self._sessions = sessions
        for session_id in sorted(sessions):
            yield session_id, self._preferred(sessions[session_id])

    async def watch(self, subscriber: coco.LiveMapSubscriber[str, localfs.File]) -> None:
        # ``LiveMapSubscriber`` is a class, not a protocol; the wrapper stands in for it.
        wrapper = cast(
            "coco.LiveMapSubscriber[str, localfs.File]", _SessionSubscriber(subscriber, self)
        )
        await self._inner.watch(wrapper)


class _SessionSubscriber:
    """Receives file changes from ``walk_dir`` and passes on session changes.

    ``walk_dir`` reports different files side by side, so two changes of one session (a file
    moved to the archive is a delete and a create) can arrive in either order and overlap.
    Each change first updates the session's set of files. Then, one at a time for a session,
    the session's state at that moment is passed on: its preferred file, or a delete when no
    file is left. The engine keeps the last operation it was given for a key, and the last
    one given here always reflects the newest set.
    """

    def __init__(
        self, subscriber: coco.LiveMapSubscriber[str, localfs.File], view: SessionFiles
    ) -> None:
        self._subscriber = subscriber
        self._view = view

    async def update_all(self) -> None:
        await self._subscriber.update_all()

    async def mark_ready(self) -> None:
        await self._subscriber.mark_ready()

    async def read_committed_state(self, key: coco.StableKey) -> Any | None:
        return await self._subscriber.read_committed_state(key)

    async def write_committed_state(self, key: coco.StableKey, value: Any) -> None:
        await self._subscriber.write_committed_state(key, value)

    async def update(self, rel: str, file: localfs.File) -> coco.ComponentMountHandle:
        session_id = self._view._session_id(rel)
        session = self._session(session_id)
        session.files[rel] = file
        return await self._pass_on(session_id, session)

    async def delete(self, rel: str) -> coco.ComponentMountHandle:
        session_id = self._view._session_id(rel)
        session = self._session(session_id)
        session.files.pop(rel, None)
        return await self._pass_on(session_id, session)

    def _session(self, session_id: str) -> _Session:
        sessions = self._view._sessions
        if session_id not in sessions:
            sessions[session_id] = _Session()
        return sessions[session_id]

    async def _pass_on(self, session_id: str, session: _Session) -> coco.ComponentMountHandle:
        session.in_flight += 1
        try:
            async with session.lock:
                # localfs awaits ready() on what this returns.
                if session.files:
                    return await self._subscriber.update(session_id, self._view._preferred(session))
                return await self._subscriber.delete(session_id)
        finally:
            # A session with no file is forgotten, with its lock, once no change of it is
            # on the way: a change that came meanwhile holds or waits for this same lock.
            session.in_flight -= 1
            sessions = self._view._sessions
            if not session.files and not session.in_flight and sessions.get(session_id) is session:
                del sessions[session_id]


@dataclass(frozen=True)
class DatabaseSession:
    """One session in an agent's database, at one version.

    The value of a session's component. The version is part of the value, so the memo of
    the component holds until the session changes in the database.
    """

    db: str
    session_id: str
    version: str


def _database_stamp(db: Path) -> tuple[tuple[int, int] | None, ...]:
    """What tells that the database may have changed: the time and size of its files."""
    stamp: list[tuple[int, int] | None] = []
    for path in (db, db.with_name(db.name + "-wal")):
        try:
            st = path.stat()
        except OSError:
            stamp.append(None)
        else:
            stamp.append((st.st_mtime_ns, st.st_size))
    return tuple(stamp)


class DatabaseUnreadableError(RuntimeError):
    """An agent's database cannot be listed now. A full pass that meets it stops, so that
    the sessions of the database keep their rows."""


class DatabaseSessions:
    """The sessions of one agent database, as a CocoIndex ``LiveMapView``.

    The agent writes the database; nothing tells cocomem when. So the database's files are
    looked at every ``DATABASE_POLL``, and when they changed, its sessions are listed
    again: a session whose version changed is passed on, and one that is gone is deleted.

    A full pass (at the start, then every ``DATABASE_RESCAN``) runs only on a listing that
    worked, because a full pass removes every session it does not see. While the database
    cannot be read (locked for long, or in the middle of a migration), the rows of its
    sessions stay as they are, and each poll tries again.
    """

    def __init__(self, adapter: DatabaseAdapter, db: Path) -> None:
        self._adapter = adapter
        self._db = db
        self._listing: dict[str, str] = {}
        # A listing made for the next full pass, so that the pass does not list again.
        self._fresh: dict[str, str] | None = None

    def _list(self) -> dict[str, str] | None:
        """The sessions and their versions; None when the database cannot be read now.
        A database that is not there has no sessions."""
        if not self._db.exists():
            return {}
        try:
            return self._adapter.list_sessions(self._db)
        except Exception as e:  # noqa: BLE001 - whatever the database gives, try again later
            log.warning("cannot list the sessions of %s: %s: %s", self._db, type(e).__name__, e)
            return None

    def _value(self, session_id: str, version: str) -> DatabaseSession:
        return DatabaseSession(str(self._db), session_id, version)

    def __aiter__(self) -> AsyncIterator[tuple[str, DatabaseSession]]:
        return self._scan()

    async def _scan(self) -> AsyncIterator[tuple[str, DatabaseSession]]:
        listing, self._fresh = self._fresh, None
        if listing is None:
            listing = await asyncio.to_thread(self._list)
        if listing is None:
            raise DatabaseUnreadableError(f"cannot list the sessions of {self._db}")
        self._listing = listing
        for session_id in sorted(listing):
            yield session_id, self._value(session_id, listing[session_id])

    async def watch(self, subscriber: coco.LiveMapSubscriber[str, DatabaseSession]) -> None:
        loop = asyncio.get_running_loop()
        ready = False
        stamp: tuple[tuple[int, int] | None, ...] | None = None  # of the last listing
        last_full: float | None = None  # when the last full pass ran
        while True:
            full_due = last_full is None or loop.time() - last_full >= (
                DATABASE_RESCAN.total_seconds()
            )
            # Taken before the listing, so that a change made while it runs is seen next.
            new_stamp = _database_stamp(self._db)
            if full_due or new_stamp != stamp:
                started = loop.time()
                listing = await asyncio.to_thread(self._list)
                spacing = (loop.time() - started) * DATABASE_LISTING_SPACING
                if listing is None:
                    if not ready:
                        # Ready with the rows of the last run; the next poll tries again.
                        await subscriber.mark_ready()
                        ready = True
                elif full_due:
                    stamp = new_stamp
                    self._fresh = listing
                    await subscriber.update_all()
                    last_full = loop.time()
                    if not ready:
                        await subscriber.mark_ready()
                        ready = True
                else:
                    stamp = new_stamp
                    await self._apply(subscriber, listing)
                await asyncio.sleep(max(0.0, spacing - DATABASE_POLL.total_seconds()))
            await asyncio.sleep(DATABASE_POLL.total_seconds())

    async def _apply(
        self, subscriber: coco.LiveMapSubscriber[str, DatabaseSession], listing: dict[str, str]
    ) -> None:
        """Pass on what changed since the last listing."""
        before, self._listing = self._listing, listing
        handles: list[coco.ComponentMountHandle] = []
        for session_id, version in listing.items():
            if before.get(session_id) != version:
                handles.append(
                    await subscriber.update(session_id, self._value(session_id, version))
                )
        for session_id in before.keys() - listing.keys():
            handles.append(await subscriber.delete(session_id))
        for handle in handles:
            await handle.ready()


@coco.fn(memo=True)
async def process_session(
    file: localfs.File,
    src: SourceSpec,
    exclude: ExcludeSpec,
    ingest_fp: str,
    tables: SessionTables,
) -> None:
    # The path under the source root as the walk gave it: the root is not resolved, so a
    # root reached through a symbolic link gives the same relative path as any other.
    rel = file.file_path.path.relative_to(src.root)
    path = file.file_path.resolve()
    data = await file.read()
    # Parsing a large session takes a while and is pure CPU. Run it off the event loop, so
    # the daemon keeps answering clients during a scan.
    rows = await asyncio.get_running_loop().run_in_executor(
        coco.use_context(PARSE_POOL), ingest.session_rows, rel, path, data, src, exclude
    )
    if rows is None:
        return  # declares nothing, so the session's rows are removed
    _declare_rows(rows, tables)


@coco.fn(memo=True)
async def process_database_session(
    session: DatabaseSession,
    src: SourceSpec,
    exclude: ExcludeSpec,
    ingest_fp: str,
    tables: SessionTables,
) -> None:
    adapter = adapters.adapter_for(src.agent)
    if not isinstance(adapter, DatabaseAdapter):
        raise TypeError(f"the agent {src.agent!r} does not keep its sessions in a database")
    db = Path(session.db)
    loop = asyncio.get_running_loop()
    pool = coco.use_context(PARSE_POOL)
    data = await loop.run_in_executor(pool, adapter.export_session, db, session.session_id)
    if data is None:
        return  # gone between the listing and now; declares nothing
    rows = await loop.run_in_executor(
        pool,
        ingest.session_rows,
        PurePath(session.session_id),
        db,
        data,
        src,
        exclude,
        adapters.database_raw_path(db, session.session_id),
    )
    if rows is not None:
        _declare_rows(rows, tables)


def _declare_rows(rows: SessionRows, tables: SessionTables) -> None:
    by_table: dict[str, list[Any]] = {
        "sessions": [rows.session],
        "events": rows.events,
        "turns": rows.turns,
        "file_touches": rows.file_touches,
        "commands": rows.commands,
        "links": rows.links,
    }
    for table_def, target in zip(schema.TABLES, tables, strict=True):
        for row in by_table[table_def.name]:
            target.declare_row(row=row)


async def _mount_tables() -> SessionTables:
    """The six table targets, with their indexes, the full-text index and the views.

    The connector creates the tables from the row types, and owns what is derived from
    them: it creates each index and view, keeps the full-text index in step with the rows
    inside the transaction that writes them, and rebuilds one whose definition changed.
    """
    targets: list[coco_sqlite.TableTarget[Any]] = []
    for t in schema.TABLES:
        target: coco_sqlite.TableTarget[Any] = await coco_sqlite.mount_table_target(
            db=STORE_DB,
            table_name=t.name,
            table_schema=await coco_sqlite.TableSchema.from_class(
                t.row, primary_key=list(t.primary_key)
            ),
        )
        for table_name, columns in schema.INDEXES:
            if table_name == t.name:
                target.declare_index(columns=list(columns))
        if t.name == schema.FTS_BASE_TABLE:
            target.declare_fts_index(
                name=schema.FTS_TABLE,
                columns=list(schema.FTS_COLUMNS),
                tokenize=schema.FTS_TOKENIZE,
            )
            target.declare_fts_index(
                name=schema.FTS_TRIGRAM_TABLE,
                columns=list(schema.FTS_COLUMNS),
                tokenize=schema.FTS_TRIGRAM_TOKENIZE,
            )
        if t.name == schema.VIEW_BASE_TABLE:
            for view, (select, _doc) in schema.VIEWS.items():
                target.declare_sql_command_attachment(
                    name=f"view_{view}",
                    setup_sql=f"DROP VIEW IF EXISTS {view}; CREATE VIEW {view} AS {select}",
                    teardown_sql=f"DROP VIEW IF EXISTS {view}",
                )
        targets.append(target)
    return tuple(targets)


@coco.fn
async def process_source(
    src: SourceSpec, exclude: ExcludeSpec, ingest_fp: str, tables: SessionTables
) -> None:
    adapter = adapters.adapter_for(src.agent)
    if isinstance(adapter, DatabaseAdapter):
        await coco.mount_each(
            process_database_session,
            DatabaseSessions(adapter, Path(src.root)),
            src,
            exclude,
            ingest_fp,
            tables,
        )
        return
    files = localfs.walk_dir(
        Path(src.root),
        recursive=True,
        live=True,
        path_matcher=_AdapterMatcher(adapter),
        debounce=LIVE_DEBOUNCE,
        debounce_max_wait=LIVE_DEBOUNCE_MAX_WAIT,
    )
    inner = cast("coco.LiveMapView[str, localfs.File]", files.items())  # live=True gives one
    sessions = SessionFiles(inner, adapter)
    await coco.mount_each(process_session, sessions, src, exclude, ingest_fp, tables)


class Pipeline:
    """Owns the CocoIndex environment and the one live update. Used by the daemon."""

    def __init__(self, paths: Paths, settings: Settings) -> None:
        self._paths = paths
        self._sources = settings.enabled_specs()
        self._exclude = settings.exclude
        self._task: asyncio.Task[None] | None = None
        self._scanned = False  # the first scan is done
        self._failure: str | None = None  # why the live update ended
        self._settled = asyncio.Event()  # set when either of the two above is
        self._errors: deque[str] = deque(maxlen=50)
        self._stats: dict[str, dict[str, int]] = {}
        self._conn: coco_sqlite.ManagedConnection | None = None
        self._env: coco.Environment | None = None
        self._pool: ThreadPoolExecutor | None = None

    @property
    def sources(self) -> tuple[SourceSpec, ...]:
        return self._sources

    @property
    def phase(self) -> str:
        if self._failure is not None:
            return PHASE_FAILED
        return PHASE_LIVE if self._scanned else PHASE_SCANNING

    def failure(self) -> str | None:
        """Why the live update ended, when the phase is ``failed``. The index is then no
        longer kept in step with the session files."""
        return self._failure

    def recent_errors(self) -> list[str]:
        return list(self._errors)

    def source_errors(self) -> dict[str, str]:
        """Current problems of sources, by name. Checked when asked."""
        out: dict[str, str] = {}
        for src in self._sources:
            if isinstance(adapters.adapter_for(src.agent), DatabaseAdapter):
                if not Path(src.root).is_file():
                    out[src.name] = f"{src.root} is not a file"
            elif not Path(src.root).is_dir():
                out[src.name] = f"{src.root} is not a directory"
        return out

    def stats(self) -> dict[str, Any]:
        return dict(self._stats)

    async def start(self) -> None:
        """Create the environment and start the live update. Returns at once."""
        check_cocoindex()
        conn = coco_sqlite.connect(str(self._paths.store_db), load_vec=False)
        pool = ThreadPoolExecutor(max_workers=PARSE_THREADS, thread_name_prefix="cocomem-parse")
        try:
            context = coco.ContextProvider()
            context.provide(STORE_DB, conn)
            context.provide(PARSE_POOL, pool)
            env = coco.Environment(
                coco.Settings.from_env(self._paths.cocoindex_db), context_provider=context
            )
            fingerprint = ingest.fingerprint()
            sources, exclude, record_error = self._sources, self._exclude, self._record_error

            @coco.fn
            async def app_main() -> None:
                tables = await _mount_tables()
                async with coco.exception_handler(record_error):
                    for src in sources:
                        await coco.mount(
                            coco.component_subpath("source", src.name),
                            process_source,
                            src,
                            exclude,
                            fingerprint,
                            tables,
                        )

            app: coco.App[[], None] = coco.App(
                coco.AppConfig(
                    name="cocomem", environment=env, max_inflight_components=MAX_INFLIGHT_SESSIONS
                ),
                app_main,
            )
        except BaseException:
            # Nothing uses them yet, so both can be closed here.
            pool.shutdown(wait=False)
            conn.close()
            raise
        self._conn, self._pool, self._env = conn, pool, env
        self._task = asyncio.ensure_future(self._run(app))

    def _record_error(self, exc: BaseException, ctx: coco.ExceptionContext) -> None:
        message = f"{ctx.stable_path}: {type(exc).__name__}: {exc}"
        log.error("component failed: %s", message)
        self._errors.append(message[:500])

    async def _run(self, app: coco.App[[], None]) -> None:
        """The live update. Ends only when it is cancelled, or with a failure that is
        logged and kept for ``failure()``: nothing is left for a caller to retrieve."""
        try:
            async for snapshot in app.update(live=True).watch():
                if snapshot.status == coco.UpdateStatus.READY and not self._scanned:
                    log.info("first scan done")
                    self._scanned = True
                    self._settled.set()
                self._stats = _stats_dict(snapshot.stats)
        except Exception as e:
            log.exception("the live update stopped; the index is no longer updated")
            self._failure = f"the live update stopped: {type(e).__name__}: {e}"[:500]
            self._settled.set()

    async def wait_ready(self, timeout_s: float) -> bool:
        """Wait until the first scan is done. False at the timeout, and False at once when
        the live update has failed: see ``phase``."""
        if self._failure is None and not self._scanned:
            try:
                await asyncio.wait_for(self._settled.wait(), timeout=timeout_s)
            except TimeoutError:
                return False
        return self._failure is None

    async def stop(self) -> None:
        task, self._task = self._task, None
        env, self._env = self._env, None
        pool, self._pool = self._pool, None
        # The SQLite connection is not closed here. A write of the cancelled update can still
        # be running in a worker thread, and closing a connection under it crashes the
        # process. The daemon exits right after this; the connection goes with the process.
        self._conn = None
        try:
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    # The cancellation sent two lines above ends here. One that was sent
                    # to this task goes on.
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise
            if env is not None:
                try:
                    await asyncio.to_thread(env.close)  # waits for writes in flight
                except Exception:
                    log.exception("the CocoIndex environment could not be closed")
        finally:
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)


def _stats_dict(stats: coco.UpdateStats | None) -> dict[str, dict[str, int]]:
    """The counters of each kind of component, by its name."""
    by_component: Mapping[str, coco.ComponentStats] = stats.by_component if stats else {}
    return {name: counters._asdict() for name, counters in by_component.items()}
