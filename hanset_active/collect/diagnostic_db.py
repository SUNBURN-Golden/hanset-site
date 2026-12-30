"""Bounded SQLite reads for diagnostics. Never migrate or initialize a store."""
from contextlib import contextmanager
import sqlite3
import stat
from time import monotonic


def _signature(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise sqlite3.OperationalError('unsafe_database_path')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class LedgerConnection(sqlite3.Connection):
    audit_dir = None


@contextmanager
def ledger(path, *, seconds=3):
    """Use WAL when present. Avoid creating sidecars on a checkpointed store.

    SQLite can try to initialize -shm even with mode=ro. An immutable read
    ignores WAL, so only use it with no sidecars and discard the result if
    the file or this condition changed during the read.
    """
    path = path.absolute()
    initial = _signature(path)
    if initial is None:
        yield None
        return
    sidecars = [path.with_name(path.name + suffix) for suffix in ('-wal', '-shm', '-journal')]
    wal, shm, journal = map(_signature, sidecars)
    if journal or bool(wal) != bool(shm):
        raise sqlite3.OperationalError('database_transition')
    uri = path.as_uri() + '?mode=ro' + ('' if wal else '&immutable=1')
    db = sqlite3.connect(uri, uri=True, timeout=0.25, factory=LedgerConnection)
    try:
        deadline = monotonic() + seconds
        db.set_progress_handler(lambda: monotonic() >= deadline, 1000)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        yield db
        if not wal and (any(map(_signature, sidecars)) or _signature(path) != initial):
            raise sqlite3.OperationalError('database_changed')
    finally:
        db.close()
