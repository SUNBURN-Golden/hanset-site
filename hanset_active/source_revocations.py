"""Cross-store, append-only source decisions. The audit commits before any projection."""
from pathlib import Path
from urllib.parse import urlsplit
import sqlite3

from .db import deterministic_id
from .network_store import AUDIT_FILE
from .util.source_policy import POLICY_VERSION, collection_denial, resource_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_decisions (
    revision INTEGER PRIMARY KEY, subject_kind TEXT NOT NULL, subject_key TEXT NOT NULL,
    scope TEXT NOT NULL, reason_code TEXT NOT NULL, policy_version TEXT NOT NULL,
    maintenance_id TEXT NOT NULL, effective_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(subject_kind,subject_key,scope,policy_version)
);
"""
CONFIRMED = frozenset({'denied_host', 'personal_data', 'foreign_branch', 'foreign_document',
                       'foreign_event', 'static_asset', 'framework_asset', 'unattributed_event', 'source_revoked'})


def key(url):
    from .util.urls import canonicalize
    try:
        # Keep an escaped slash distinct from a path separator.
        parts = urlsplit(canonicalize(url, preserve_path=True))
        identity = parts._replace(path=resource_path(parts.path).rstrip('/')).geturl()
    except (ValueError, TypeError, AttributeError):
        identity = str(url)
    return deterministic_id('web-target', identity)


def record(audit, urls, reason, maintenance_id=POLICY_VERSION):
    if reason not in CONFIRMED:
        return
    with audit:
        audit.executemany("""INSERT OR IGNORE INTO source_decisions
            (subject_kind,subject_key,scope,reason_code,policy_version,maintenance_id)
            VALUES ('target',?,'*',?,?,?)""",
            ((key(url), reason, POLICY_VERSION, maintenance_id) for url in urls if url))


def directory(db):
    if db is None:
        return None
    if path := getattr(db, 'audit_dir', None):
        return path
    path = db.execute('PRAGMA database_list').fetchone()[2]
    if path:
        folder = Path(path).parent
        return folder.parent / 'active' if Path(path).name == 'collector.sqlite3' else folder


def snapshot(folder):
    """Missing pre-policy stores are empty. Never ignore an unreadable ledger."""
    if folder is None:
        return 0, {}
    from .collect.diagnostic_db import ledger
    with ledger(folder / AUDIT_FILE) as audit:
        if audit is None or not audit.execute(
                "SELECT 1 FROM sqlite_master WHERE name='source_decisions'").fetchone():
            return 0, {}
        rows = audit.execute("""SELECT revision, subject_key, reason_code FROM source_decisions
            WHERE subject_kind='target' AND scope='*' ORDER BY revision""").fetchall()
        return (rows[-1][0] if rows else 0), {r[1]: r[2] for r in rows}


def denied(db, *urls):
    if any(url and collection_denial(url) for url in urls):
        return True
    try:
        _, decisions = snapshot(directory(db))
    except (OSError, sqlite3.Error):
        return True
    return bool(decisions) and any(url and key(url) in decisions for url in urls)
