"""Twin DB (separate from the active-bot store and from the code checkout)."""
import json
import os
import sqlite3
from pathlib import Path
from hanset_active.config import REPO_ROOT
from hanset_active.db import deterministic_id
from hanset_active.util.timeutil import kst_now

DEFAULT_DIR = Path(os.environ.get('HANSET_TWIN_DIR', '/workspace/hanset-data/twin'))
DEFAULT_ACTIVE = Path(os.environ.get('HANSET_ACTIVE_DIR', '/workspace/hanset-data/active')) / 'active.sqlite3'

def connect(path, *, initialize=True):
    location = str(path)
    if location != ':memory:':
        resolved = Path(path).resolve()
        if REPO_ROOT in resolved.parents:
            raise ValueError('Twin database must be outside checkout')
        if initialize:
            resolved.parent.mkdir(parents=True, exist_ok=True)
        else:
            location = resolved.as_uri() + '?mode=rw'
    db = sqlite3.connect(location, uri=not initialize, timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    if not initialize:
        return db
    # Existing populated stores need the locked, backed-up maintenance path.
    if (db.execute("SELECT 1 FROM sqlite_master WHERE name='entities'").fetchone()
            and db.execute("SELECT 1 FROM entities LIMIT 1").fetchone()
            and not db.execute("SELECT 1 FROM sqlite_master WHERE name='entity_exclusions'").fetchone()):
        db.close()
        raise ValueError('Run entity-hygiene --apply before opening this Twin store')
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('CREATE TABLE IF NOT EXISTS schema_version(version TEXT PRIMARY KEY, applied_at TEXT)')
    with db:
        db.execute('BEGIN IMMEDIATE')
        migrate(db)
    return db


def migrate(db):
    """Apply pending SQL within the caller's transaction, without executescript commits."""
    if not db.in_transaction:
        raise RuntimeError('Migration requires a transaction')
    for sql in sorted((Path(__file__).parent / 'migrations').glob('*.sql')):
        if db.execute('SELECT 1 FROM schema_version WHERE version=?', (sql.name,)).fetchone():
            continue
        script = sql.read_text(encoding='utf-8')
        start = 0
        for index, char in enumerate(script):
            if char == ';' and sqlite3.complete_statement(script[start:index + 1]):
                db.execute(script[start:index + 1])
                start = index + 1
        if script[start:].strip():
            db.execute(script[start:])
        db.execute('INSERT INTO schema_version VALUES (?,?)', (sql.name, kst_now().isoformat()))

def open_active_readonly(path):
    """Active-bot store is opened read-only; the twin never writes to it."""
    db = sqlite3.connect(f'file:{Path(path).resolve()}?mode=ro', uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    return db

def vhash(value):
    return deterministic_id('v', value)

def dumps(value):
    return None if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True)
