import contextlib
import logging
import os
import sqlite3
import sys
from pathlib import Path
from sqlalchemy import event
from sqlmodel import create_engine

from .schema import migrate
from ..paths import DATABASE_URL, DB_PATH

log = logging.getLogger(__name__)


def validate_database_directory():
    """Validate that the database directory exists and is writable."""
    db_dir = Path(DB_PATH)

    if not db_dir.exists():
        try:
            log.info(f"Creating database directory: {db_dir}")
            db_dir.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            error_msg = (
                f"\n{'='*60}\n"
                f"ERROR: Cannot create database directory\n"
                f"{'='*60}\n"
                f"Location: {db_dir}\n"
                f"Reason: Permission denied\n\n"
                f"Solution: Run one of the following commands:\n"
                f"  sudo mkdir -p {db_dir}\n"
                f"  sudo chown $USER:$USER {db_dir}\n"
                f"\nOr set a different DB_PATH in your .env file.\n"
                f"{'='*60}\n"
            )
            log.error(error_msg)
            print(error_msg, file=sys.stderr)
            sys.exit(1)
        except Exception as e:
            log.error(f"Cannot create database directory {db_dir}: {e}")
            sys.exit(1)

    if not os.access(db_dir, os.W_OK):
        log.error(f"Database directory is not writable: {db_dir}")
        sys.exit(1)

    log.info(f"Database directory validated: {db_dir}")


validate_database_directory()


def _open_wal() -> int | None:
    """Open the write-ahead log for :func:`_sync_wal`; None when there is no log to sync.

    SQLite keeps no locks on this file, so opening and closing it here is safe.
    """
    try:
        return os.open(f"{engine.url.database}-wal", os.O_RDONLY)
    except FileNotFoundError:
        return None


def _sync_wal(fd: int) -> None:
    os.fsync(fd)


class _Connection(sqlite3.Connection):
    """A connection whose commits are durable without fsyncing under the write lock.

    With ``synchronous=FULL`` SQLite fsyncs the write-ahead log inside every commit, while
    it still holds the database's only write lock: on a stalled disk one tiny commit then
    blocks every other writer until its busy timeout. ``NORMAL`` drops that fsync, and
    :meth:`commit` does it right after SQLite released the lock, so a commit still returns
    only once it is on disk. What remains under the lock is one fsync of the log's header, on
    the first commit after a checkpoint (about every 1000 log pages).

    ``commit`` raises only while nothing is committed, because its callers undo their file
    moves then. The log is therefore opened first (that can run out of file descriptors), and
    a sync that fails afterwards is logged: the rows are committed and visible, only a power
    loss before a later sync could still take them back.

    A commit that raises is rolled back here. SQLAlchemy does not do it: it would return the
    connection to the pool with the transaction open, which keeps the write lock and lets the
    connection's next user commit the refused rows.
    """

    def commit(self) -> None:
        wal = None
        try:
            try:
                if self.in_transaction:
                    wal = _open_wal()
                super().commit()
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    self.rollback()
                raise
            if wal is not None:
                try:
                    _sync_wal(wal)
                except OSError:
                    log.error("Transaction committed, but the write-ahead log could not be synced to disk",
                              exc_info=True)
        finally:
            if wal is not None:
                with contextlib.suppress(OSError):
                    os.close(wal)


engine = create_engine(DATABASE_URL, connect_args={"timeout": 5, "factory": _Connection})


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_connection, _record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")  # _Connection.commit syncs after the lock is free
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()


def create_db_and_tables():
    """Bring the database schema to the latest version (see ``db/schema.py``).

    Also records the hub's own release, so an upgraded hub's bundled release is listed.
    """
    from sqlmodel import Session

    from ..releases import record_bundled_release

    log.info("Migrating database schema...")
    migrate(engine)
    with Session(engine) as session:
        record_bundled_release(session)
    log.info("Database schema is current.")
