"""Thread-safe SQLite helper for local storage."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastaiagent._internal.serialization import whole_text

logger = logging.getLogger(__name__)


def _keep_db_perms() -> bool:
    """Resolver for ``FASTAIAGENT_DB_KEEP_PERMS`` (registered in ``ENV_FLAGS``).

    Opting *in* to leaving group/other access on ``local.db`` alone, so an
    unparseable value must mean "not opted in" — the file gets tightened.
    """
    from fastaiagent._internal.env import env_flag

    return env_flag("FASTAIAGENT_DB_KEEP_PERMS", default=False, on_unparsed=False)



def _enable_wal(conn: sqlite3.Connection, db_path: Path) -> None:
    """Put the database in WAL mode, tolerating a concurrent converter.

    ``PRAGMA journal_mode=WAL`` needs exclusive access to convert a rollback
    journal, and it does **not** honour ``busy_timeout`` while doing so — it
    returns SQLITE_BUSY immediately. So several processes opening one fresh
    ``local.db`` at the same instant would race, and all but one died with
    "database is locked" before running a single statement. That is reachable in
    the ordinary local setup, where the UI server and an agent run share a store.

    Journal mode is a property of the FILE, not the connection, so a conversion
    another process is doing is one we do not need to repeat. Read first, retry
    briefly, and if it is still contended, carry on — the winner's WAL applies to
    us too, and a rollback-journal database is slower, not broken.
    """
    for attempt in range(5):
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            if row and str(row[0]).lower() == "wal":
                return
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc).lower():
                raise
            time.sleep(0.05 * (attempt + 1))
    logger.debug("Could not switch %s to WAL — another process holds it", db_path)


def saved_text_patterns(text: str) -> list[str]:
    """``LIKE`` patterns (with ``ESCAPE '\\'``) that find ``text`` in a JSON column.

    JSON writes ``é`` as ``\\u00e9``, and once more when the value is itself JSON, as
    saved messages and tool arguments are. ``%`` and ``_`` stand for themselves.
    """
    forms = [text]
    for _ in range(3):
        forms.append(json.dumps(forms[-1])[1:-1])
    return [
        "%" + form.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        for form in dict.fromkeys(forms)
    ]


def _run(
    conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] | dict[str, Any]
) -> sqlite3.Cursor:
    """Run one statement. A TEXT column cannot hold half an emoji: SQLite refuses the
    value before it runs anything, so the statement is run again with it replaced
    (1.115.0). A fact, or the approval of a run, was lost or raised here."""
    try:
        return conn.execute(sql, params)
    except UnicodeEncodeError:
        return conn.execute(sql, whole_text(params))


class SQLiteHelper:
    """Thread-safe SQLite database wrapper.

    Usage:
        db = SQLiteHelper("path/to/db.sqlite")
        db.execute("CREATE TABLE IF NOT EXISTS t (id TEXT, data TEXT)")
        db.execute("INSERT INTO t VALUES (?, ?)", ("id1", "data1"))
        rows = db.fetchall("SELECT * FROM t")
        db.close()

    Or as a context manager:
        with SQLiteHelper("path/to/db.sqlite") as db:
            db.execute("CREATE TABLE ...")
    """

    def __init__(self, db_path: str | Path):
        # ``expanduser`` here and not only in ``SDKConfig.from_env`` because
        # direct callers exist: ``fastaiagent ui --db ~/x/local.db``, the
        # trace/eval CLIs, and user code constructing a helper by hand. Without
        # it a ``~`` path created a literal ``./~/`` directory relative to the
        # current working directory, so the same configured path resolved to a
        # different store depending on where the process was started.
        # ``":memory:"`` (1.90.0, F9). Connections are per-thread (below), and a
        # plain ``:memory:`` connection is a private, empty database — so each
        # thread, and every reconnect, saw a different one. One named
        # shared-cache in-memory database per helper gives every connection the
        # same data; it lives until ``close()`` drops the last connection. There
        # is no file, so nothing to create or chmod: ``Path(":memory:").parent``
        # is ``.``, and 1.89.0 tightened the caller's working directory to 0o700.
        self._memory_uri: str | None = None
        if str(db_path) == ":memory:":
            import uuid

            self.db_path = Path(":memory:")
            self._memory_uri = f"file:fastaiagent-mem-{uuid.uuid4().hex}?mode=memory&cache=shared"
        else:
            self.db_path = Path(os.path.expanduser(os.path.expandvars(str(db_path))))
            # ``local.db`` holds trace payloads, prompts, KB contents, and
            # (adjacent) bcrypt hashes, so it must not be group/world readable.
            # SQLite creates files with the process umask (typically 0o644), and
            # pre-v1.49 installs were only tightened at *creation* — so an
            # existing DB stayed world-readable (security_audit_2 N10). We now
            # tighten on every open, but only ever REMOVE group/other access
            # (owner bits are never touched, so the app keeps working), and never
            # when the operator opted out via ``FASTAIAGENT_DB_KEEP_PERMS=1``.
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._tighten_perms(self.db_path.parent, 0o700)
        # security_review_1.md M7 — connections are now per-thread.
        # The previous design used a single shared connection guarded by a
        # ``threading.Lock`` and ``check_same_thread=False``. That worked
        # for the existing routes but was fragile: any future code path
        # that bypassed the lock (or even released it across an ``await``)
        # could corrupt ``local.db``. With per-thread connections each
        # thread owns its own ``sqlite3.Connection``; SQLite's WAL mode
        # already serializes writers correctly, and a small write lock
        # keeps SQLITE_BUSY churn down under contention.
        self._tls = threading.local()
        # Each with the thread and the process that opened it.
        self._connections: list[tuple[threading.Thread, int, sqlite3.Connection]] = []
        self._connections_lock = threading.Lock()
        # Reentrant: ``exclusive()`` holds this for a whole read-modify-write
        # sequence while the statements inside it still go through ``execute()``.
        self._write_lock = threading.RLock()
        # In-flight statement count, so ``close()`` can wait rather than free a
        # connection another thread is executing on. Reads deliberately do NOT
        # take ``_write_lock`` — WAL serves them concurrently with writers — so
        # this counter is the only thing that sees them.
        self._inflight = 0
        self._inflight_cv = threading.Condition()
        # Backwards-compat alias: SQLiteCheckpointer (and possibly user
        # code) reaches into ``db._lock`` to wrap a multi-statement
        # transaction across two ``conn.execute`` calls. Pre-M7 the
        # helper exposed a single ``_lock``; we keep that name pointing
        # at the same lock object so existing callers keep working.
        self._lock = self._write_lock
        self._closed = False

    @staticmethod
    def _chmod_quiet(path: Path, mode: int) -> None:
        """Best-effort ``chmod``. Windows ignores POSIX bits — that's fine."""
        try:
            os.chmod(path, mode)
        except OSError:
            logger.debug("Could not chmod %s to %o", path, mode, exc_info=True)

    @staticmethod
    def _tighten_perms(path: Path, mode: int) -> None:
        """Tighten ``path`` to ``mode`` iff it currently grants group/other access.

        Only ever removes access — owner bits are untouched, so the owning
        process keeps working. No-op when the path is already owner-only, and
        when ``FASTAIAGENT_DB_KEEP_PERMS`` is set (operators who deliberately
        share the DB with a group/other). See security_audit_2 N10.
        """
        if _keep_db_perms():
            return
        try:
            current = os.stat(path).st_mode & 0o777
        except OSError:
            return
        if current & 0o077:  # any group/other bit set → tighten
            SQLiteHelper._chmod_quiet(path, mode)

    def _get_conn(self) -> sqlite3.Connection:
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed SQLiteHelper")
        conn = getattr(self._tls, "conn", None)
        if conn is not None:
            return conn
        # First time this thread asks for a connection. Note: we keep
        # ``check_same_thread=False`` so :meth:`close` can safely close
        # connections from other threads on shutdown — but every actual
        # query stays in the thread that opened it via TLS.
        if self._memory_uri is not None:
            # In memory: no WAL (there is no file to journal) and no file mode.
            conn = sqlite3.connect(self._memory_uri, uri=True, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            self._keep(conn)
            return conn
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        # ``busy_timeout`` FIRST, and the order is load-bearing: switching a
        # fresh database to WAL takes a lock of its own, so with the timeout set
        # afterwards that statement had none and returned SQLITE_BUSY the instant
        # another process was converting the same new file. That is the "database
        # is locked" seen when several processes open one ``local.db`` at once.
        conn.execute("PRAGMA busy_timeout=5000")
        _enable_wal(conn, self.db_path)
        # Wait briefly for a competing writer instead of failing immediately with
        # "database is locked". Each SQLiteHelper instance has its own
        # ``_write_lock``, but separate instances (e.g. LocalStorageProcessor vs
        # PlatformSpanExporter's TraceStore) and separate processes (the Local UI
        # server) share only SQLite's file lock — WAL serializes writers, and this
        # timeout absorbs the brief overlap. Strictly safer: it can only turn an
        # immediate error into a short wait.
        # Tighten the DB file on every open (N10) — covers both freshly-created
        # files (SQLite uses the umask, typically 0o644) and pre-existing
        # world-readable DBs from older installs. Only removes group/other bits.
        self._tighten_perms(self.db_path, 0o600)
        # Overwrite what a DELETE or UPDATE removes (1.115.0). SQLite only marks
        # the space free, so a purged prompt or a scrubbed key could still be
        # read in the file. Per connection, and any SQLite reads the result.
        conn.execute("PRAGMA secure_delete=ON")
        self._keep(conn)
        return conn

    def _keep(self, conn: sqlite3.Connection) -> None:
        """Keep ``conn`` for this thread, and close those whose thread has ended (1.115.0).

        They stayed open until :meth:`close`. Checkpoints go to the plane on a new thread
        each, and a web server may run each agent on one, so a program that stays up ran out
        of open files. A forked child leaves its parent's connections alone: the parent may
        have been using one at that moment, and closing the copy would then never return.
        """
        pid = os.getpid()
        with self._connections_lock:
            ended = [c for c in self._connections if c[1] == pid and not c[0].is_alive()]
            self._connections = [c for c in self._connections if c not in ended]
            self._connections.append((threading.current_thread(), pid, conn))
        self._tls.conn = conn
        for _, _, old in ended:
            try:
                old.close()
            except sqlite3.Error:
                logger.debug("Could not close an ended thread's connection", exc_info=True)

    @contextmanager
    def _statement(self) -> Iterator[None]:
        """Count one in-flight statement, so ``close()`` can wait for it.

        Closing a SQLite connection while another thread is executing on it is
        undefined behaviour, and in practice a **segmentation fault** — not an
        exception you can catch. ``check_same_thread=False`` permits the shared
        use; it does not make the close safe.
        """
        with self._inflight_cv:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed SQLiteHelper")
            self._inflight += 1
        try:
            yield
        finally:
            with self._inflight_cv:
                self._inflight -= 1
                if self._inflight == 0:
                    self._inflight_cv.notify_all()

    def _in_exclusive(self) -> bool:
        return getattr(self._tls, "exclusive_depth", 0) > 0

    @contextmanager
    def exclusive(self) -> Iterator[sqlite3.Connection]:
        """Hold SQLite's write lock for a whole read-modify-write sequence.

        :meth:`execute` commits every statement, which is right for an ordinary
        write and wrong for a schema migration: another **process** can pass its
        own version check in the gap between two of our statements and then
        collide with the schema we just changed. That is not hypothetical — it
        is ``sqlite3.OperationalError: trigger spans_fts_ai already exists``,
        which took down a CI gate and fires in the ordinary local setup where
        the UI and an agent share one ``local.db``.

        ``BEGIN IMMEDIATE`` takes the write lock up front, so the check and the
        change are one step as far as every other process is concerned. Nested
        :meth:`execute` calls inside the block run on the same connection and do
        **not** commit; the block commits once on exit and rolls back on error.
        """
        conn = self._get_conn()
        with self._write_lock:
            depth = getattr(self._tls, "exclusive_depth", 0)
            if depth:  # already inside one — join it rather than nesting BEGINs
                self._tls.exclusive_depth = depth + 1
                try:
                    yield conn
                finally:
                    self._tls.exclusive_depth = depth
                return
            conn.execute("BEGIN IMMEDIATE")
            self._tls.exclusive_depth = 1
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                self._tls.exclusive_depth = 0

    @contextmanager
    def _commit_or_undo(self, conn: sqlite3.Connection) -> Iterator[None]:
        """Commit what runs inside, or roll it back when it fails (1.116.0).

        Python opens a transaction before a write and leaves it open when the write
        fails. From its next read on, this thread then saw ``local.db`` as it was at
        that read, and each later write failed at once with "database is locked". The
        trace sender went on sending the same old spans and never a new one.

        Inside :meth:`exclusive` the whole block decides, not one statement.
        """
        if self._in_exclusive():
            yield
            return
        try:
            yield
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def execute(self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()) -> sqlite3.Cursor:
        """Execute a SQL statement."""
        conn = self._get_conn()
        with self._statement(), self._write_lock, self._commit_or_undo(conn):
            return _run(conn, sql, params)

    def executemany(
        self, sql: str, params_list: list[tuple[Any, ...] | dict[str, Any]]
    ) -> sqlite3.Cursor:
        """Execute a SQL statement with multiple parameter sets: all of them, or none."""
        conn = self._get_conn()
        with self._statement(), self._write_lock, self._commit_or_undo(conn):
            return conn.executemany(sql, params_list)

    def fetchone(
        self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()
    ) -> dict[str, Any] | None:
        """Execute a query and return the first row as a dict."""
        # Reads run on the calling thread's own connection — SQLite WAL
        # serves them concurrently with writers, so we don't take the
        # write lock here.
        conn = self._get_conn()
        with self._statement():
            cursor = _run(conn, sql, params)
            row = cursor.fetchone()
        if row is None:
            return None
        return dict(row)

    def fetchall(
        self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()
    ) -> list[dict[str, Any]]:
        """Execute a query and return all rows as dicts."""
        conn = self._get_conn()
        with self._statement():
            cursor = _run(conn, sql, params)
            return [dict(row) for row in cursor.fetchall()]

    def erase_deleted(self, *, rebuild: bool = False) -> str | None:
        """Finish making deleted content unreadable in the file (1.115.0).

        ``secure_delete`` overwrites each deleted row, but its words stay in a
        full-text index until the index is merged, and its old pages stay in the
        ``-wal`` file while another program has the database open. ``rebuild``
        also rewrites the whole file, which clears what was deleted before
        1.115.0 and makes the file smaller. It takes 10 to 15 seconds for 1 GB,
        holds off other writers for about 5 of them (the most they wait), and
        needs free disk space up to twice the file.

        Returns ``None``, or why it could not finish. Never raises: the rows are
        gone from every query either way.
        """
        if self._memory_uri is not None:
            return None
        try:
            for row in self.fetchall(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND sql LIKE '%USING fts5%'"
            ):
                self._merge_index(row["name"])
            if rebuild:
                self.execute("VACUUM")
            # Another connection's own checkpoint makes this one return at once,
            # without the usual wait, so try again for as long as that wait.
            deadline = time.monotonic() + 5
            while (self.fetchone("PRAGMA wal_checkpoint(TRUNCATE)") or {}).get("busy"):
                if time.monotonic() > deadline:
                    return "another program is using it"
                time.sleep(0.05)
        except sqlite3.Error as exc:
            logger.debug("Could not erase deleted content in %s", self.db_path, exc_info=True)
            return str(exc)
        return None

    def _merge_index(self, name: str) -> None:
        """Merge a full-text index, which drops the words of deleted rows.

        In small steps, as SQLite documents, with a pause so that other writers get
        in between. ``optimize`` does it in one, and holds them off for seconds at 1 GB.
        """
        conn = self._get_conn()
        pages = -250  # negative: start on the whole index, then carry on
        while True:
            before = conn.total_changes
            self.execute(f"INSERT INTO {name}({name}, rank) VALUES ('merge', ?)", (pages,))
            if pages > 0 and conn.total_changes - before < 2:  # nothing left to merge
                return
            pages = 250
            time.sleep(0.005)

    def close(self, timeout: float = 5.0) -> None:
        """Close every per-thread connection opened so far.

        **Waits for in-flight statements first.** ``check_same_thread=False``
        lets another thread share these connections — the platform replica's
        drain thread does exactly that — and closing one while it is mid-query
        is undefined behaviour in SQLite. In practice it is a segmentation
        fault, which is not an exception anyone can catch: it takes the whole
        process down, and the crash lands wherever the interpreter happened to
        be rather than here.

        If a statement is still running when ``timeout`` expires, the connection
        is deliberately **left open**. A leaked connection is reclaimed when the
        process exits; a segfault is not recoverable at all.
        """
        with self._inflight_cv:
            self._closed = True
            deadline = time.monotonic() + timeout
            while self._inflight and time.monotonic() < deadline:
                self._inflight_cv.wait(timeout=0.05)
            still_running = self._inflight

        if still_running:
            logger.warning(
                "close() found %d statement(s) still running on %s after %.1fs — "
                "leaving those connections open rather than risking a crash",
                still_running,
                self.db_path,
                timeout,
            )
            return

        with self._connections_lock:
            for _, _, conn in self._connections:
                try:
                    conn.close()
                except sqlite3.Error:
                    logger.debug("close() failed on a per-thread connection", exc_info=True)
            self._connections.clear()
        # Drop the TLS holder so any later reuse fails fast (rather than
        # quietly opening a fresh connection on a closed helper).
        self._tls = threading.local()

    def __enter__(self) -> SQLiteHelper:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
