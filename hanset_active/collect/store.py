"""Collector claims live outside the checkout and outside the site/twin stores."""
import hashlib
import json
import os
import re
import sqlite3
import struct
from collections import Counter, defaultdict
from hanset_active.crawl_policy import is_korean_news
from hanset_active.locks import hostname
from hanset_active.util.urls import canonicalize

from datetime import datetime, timedelta
from functools import cache

from hanset_active.db import deterministic_id
from hanset_active.extract import fields
from hanset_active.util.timeutil import kst_now

from . import CollectError, revocations, runtime
from .config import BLOCK_COOLDOWN_DAYS, UNCHANGED_COOLDOWN_DAYS, outside
from .ground import FIELDS, secrets, valid_claim_value
from .normalize import stable_json
from .safety import evidence_rejection, venue_identity_safe

FULL_HASH_VERSION = 'full-nfkc-1'

SCHEMA = '''
CREATE TABLE IF NOT EXISTS receipts (
    receipt_id TEXT PRIMARY KEY,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('web', 'instagram')),
    source_url TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    disposition TEXT NOT NULL,
    created_at TEXT NOT NULL,
    storage_scope TEXT NOT NULL DEFAULT 'default',
    UNIQUE (storage_scope, source_kind, source_url, content_hash)
);
CREATE TABLE IF NOT EXISTS claims (
    claim_id TEXT PRIMARY KEY,
    receipt_id TEXT NOT NULL,
    venue_id TEXT NOT NULL,
    venue_key TEXT NOT NULL,
    field TEXT NOT NULL,
    value_json TEXT NOT NULL,
    quote TEXT NOT NULL,
    source_url TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_type TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status = 'source_claim'),
    rights TEXT NOT NULL CHECK (rights = 'internal_review_only'),
    rule_id TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    evidence_origin TEXT,
    evidence_role TEXT,
    verbatim_source INTEGER,
    FOREIGN KEY (receipt_id) REFERENCES receipts(receipt_id),
    CHECK (
        (evidence_origin = 'web_verbatim' AND evidence_role = 'page_span' AND verbatim_source = 1)
        OR (evidence_origin = 'operator_summary' AND evidence_role = 'summary_span' AND verbatim_source = 0)
    )
);
'''
CANDIDATE_SCHEMA = '''
CREATE TABLE IF NOT EXISTS fact_candidates (
    candidate_id TEXT PRIMARY KEY,
    venue_id TEXT NOT NULL,
    venue_key TEXT NOT NULL,
    field TEXT NOT NULL,
    qualifiers_json TEXT NOT NULL,
    normalized_value_json TEXT NOT NULL,
    normalizer_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status = 'fact_candidate'),
    rights TEXT NOT NULL CHECK (rights = 'internal_review_only'),
    review_state TEXT NOT NULL CHECK (review_state IN
        ('awaiting_review', 'needs_confirmation', 'evidence_hold')),
    assessment_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    changed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fact_candidate_claims (
    candidate_id TEXT NOT NULL REFERENCES fact_candidates(candidate_id),
    claim_id TEXT NOT NULL REFERENCES claims(claim_id),
    PRIMARY KEY (candidate_id, claim_id)
);
CREATE INDEX IF NOT EXISTS fact_candidates_review ON fact_candidates(review_state);
CREATE INDEX IF NOT EXISTS fact_candidate_claims_claim ON fact_candidate_claims(claim_id);
'''
RECONCILIATION_TABLE = '''
CREATE TABLE IF NOT EXISTS claim_reconciliations (
    reconciliation_id INTEGER PRIMARY KEY,
    claim_id TEXT NOT NULL REFERENCES claims(claim_id),
    disposition TEXT NOT NULL CHECK (disposition IN ('model_confirmed','superseded','restored')),
    at TEXT NOT NULL,
    source_receipt_id TEXT NOT NULL REFERENCES receipts(receipt_id),
    extractor TEXT NOT NULL CHECK (extractor IN ('model','rules')),
    rules_version TEXT,
    reason TEXT
)
'''
RECONCILIATION_INDEX = '''
CREATE INDEX IF NOT EXISTS claim_reconciliations_claim ON claim_reconciliations(claim_id)
'''
RECONCILIATION_TRIGGERS = (
    '''
CREATE TRIGGER IF NOT EXISTS claim_reconciliations_immutable_update BEFORE UPDATE ON claim_reconciliations
BEGIN SELECT RAISE(ABORT, 'immutable_reconciliation'); END
''',
    '''
CREATE TRIGGER IF NOT EXISTS claim_reconciliations_immutable_delete BEFORE DELETE ON claim_reconciliations
BEGIN SELECT RAISE(ABORT, 'immutable_reconciliation'); END
''',
)
_LATEST_RECONCILIATION = '''
 LEFT JOIN claim_reconciliations x ON x.reconciliation_id=(
    SELECT reconciliation_id FROM claim_reconciliations WHERE claim_id=c.claim_id
    ORDER BY reconciliation_id DESC LIMIT 1)
'''
_PROVENANCE = {
    'web': ('web_verbatim', 'page_span', 1),
    'instagram': ('operator_summary', 'summary_span', 0),
}

# Additive internal review storage; existing claims are never relabeled.
CHANGE_SCHEMA = '''
CREATE TABLE IF NOT EXISTS web_change_observations (
    observation_id TEXT PRIMARY KEY,
    observed_seq INTEGER NOT NULL UNIQUE,
    day TEXT NOT NULL,
    venue_id TEXT NOT NULL, venue_key TEXT NOT NULL,
    source_identity TEXT NOT NULL, target_fingerprint TEXT NOT NULL,
    requested_url TEXT NOT NULL, final_url TEXT NOT NULL,
    content_hash TEXT NOT NULL, observed_at TEXT NOT NULL,
    values_json TEXT NOT NULL,
    detector_version TEXT NOT NULL, normalizer_version TEXT NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0 CHECK (processed IN (0,1,2)),
    diagnostic TEXT,
    UNIQUE (day, venue_id, venue_key, source_identity, content_hash, target_fingerprint)
);
CREATE TABLE IF NOT EXISTS web_change_baselines (
    venue_id TEXT NOT NULL, venue_key TEXT NOT NULL,
    field TEXT NOT NULL, qualifier_key TEXT NOT NULL,
    source_identity TEXT NOT NULL, target_fingerprint TEXT NOT NULL,
    value_json TEXT NOT NULL, comparison_key TEXT NOT NULL,
    value_kind TEXT NOT NULL CHECK (value_kind IN ('observation','bootstrap_claim')),
    source_observation_id TEXT, source_claim_id TEXT,
    observed_at TEXT NOT NULL, observed_seq INTEGER NOT NULL,
    detector_version TEXT NOT NULL, normalizer_version TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('active','needs_rebaseline')),
    last_event_id TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY (venue_id, venue_key, field, qualifier_key, source_identity, target_fingerprint),
    CHECK ((source_observation_id IS NOT NULL) != (source_claim_id IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS web_change_events (
    change_id TEXT PRIMARY KEY, event_seq INTEGER NOT NULL UNIQUE,
    event_kind TEXT NOT NULL CHECK (event_kind IN
      ('hours','price_day_pass','closures','qualifier_added','qualifier_missing','authorization_changed')),
    venue_id TEXT NOT NULL, venue_key TEXT NOT NULL,
    field TEXT NOT NULL, qualifier_key TEXT NOT NULL,
    source_identity TEXT NOT NULL, target_fingerprint TEXT NOT NULL,
    requested_url TEXT NOT NULL, final_url TEXT NOT NULL,
    old_value_json TEXT, new_value_json TEXT,
    old_comparison_key TEXT, new_comparison_key TEXT,
    old_observation_id TEXT, new_observation_id TEXT,
    predecessor_observation_id TEXT, predecessor_claim_id TEXT,
    observed_at TEXT NOT NULL, checked TEXT NOT NULL,
    detector_version TEXT NOT NULL, normalizer_version TEXT NOT NULL,
    review_reason TEXT, usable_for_viral INTEGER NOT NULL CHECK (usable_for_viral IN (0,1)),
    rights TEXT NOT NULL CHECK (rights='internal_review_only'),
    auto_publish_to_site INTEGER NOT NULL CHECK (auto_publish_to_site=0),
    created_at TEXT NOT NULL,
    CHECK (event_kind NOT IN ('hours','price_day_pass','closures') OR
      ((predecessor_observation_id IS NOT NULL) != (predecessor_claim_id IS NOT NULL)))
);
CREATE TRIGGER IF NOT EXISTS web_change_events_immutable_update BEFORE UPDATE ON web_change_events
BEGIN SELECT RAISE(ABORT, 'immutable_event'); END;
CREATE TRIGGER IF NOT EXISTS web_change_events_immutable_delete BEFORE DELETE ON web_change_events
BEGIN SELECT RAISE(ABORT, 'immutable_event'); END;
CREATE TABLE IF NOT EXISTS web_change_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS web_change_pending ON web_change_observations(processed,observed_seq);
'''

BLOCK_SCHEMA = '''
CREATE TABLE IF NOT EXISTS web_target_blocks (
    url_hash TEXT PRIMARY KEY,
    disposition TEXT NOT NULL CHECK (disposition IN ('robots_disallowed','login_wall','blocked')),
    blocked_at TEXT NOT NULL,
    requested_url TEXT,
    effective_url TEXT,
    effective_host TEXT,
    policy_class TEXT
);
CREATE TABLE IF NOT EXISTS web_block_releases (
    url_hash TEXT NOT NULL,
    blocked_at TEXT NOT NULL,
    requested_url TEXT NOT NULL,
    effective_url TEXT,
    released_at TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (url_hash, blocked_at)
);
'''
_BLOCK_DISPOSITIONS = frozenset({'robots_disallowed', 'login_wall', 'blocked'})

WEB_TARGET_SCHEMA = '''
CREATE TABLE IF NOT EXISTS web_target_observations (
    url_hash TEXT PRIMARY KEY,
    content_hash TEXT,
    disposition TEXT NOT NULL CHECK (disposition IN
      ('applied','duplicate','empty_extraction','pending_extraction',
       'robots_disallowed','login_wall','blocked','empty_body','error',
       'excluded','denied','asset_document','off_domain','policy_page')),
    observed_at TEXT NOT NULL
);
'''
_HASH = re.compile(r'[0-9a-f]{64}')


def _valid_hash(value):
    return isinstance(value, str) and bool(_HASH.fullmatch(value))


class ClaimConnection(sqlite3.Connection):
    audit_dir = None


def connect(directory):
    directory = outside(directory)
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    path = directory / 'collector.sqlite3'
    if path.is_symlink():
        raise CollectError('state_corrupt')
    db = sqlite3.connect(path, timeout=30, factory=ClaimConnection)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA foreign_keys=ON')
    db.executescript(SCHEMA)
    db.executescript(CANDIDATE_SCHEMA)
    # Replacing the old global UNIQUE constraint requires rebuilding receipts.
    legacy = not any(c[1] == 'storage_scope' for c in db.execute('PRAGMA table_info(receipts)'))
    if legacy:
        db.execute('PRAGMA foreign_keys=OFF')
    with db:
        db.execute('BEGIN IMMEDIATE')
        _migrate(db)
        if legacy and db.execute('PRAGMA foreign_key_check').fetchone():
            raise CollectError('state_corrupt')
    db.execute('PRAGMA foreign_keys=ON')
    db.executescript(CHANGE_SCHEMA)
    db.executescript(BLOCK_SCHEMA)
    with db:
        db.execute('BEGIN IMMEDIATE')
        _add_columns(db, 'web_target_blocks', {
            'requested_url': 'TEXT', 'effective_url': 'TEXT', 'effective_host': 'TEXT', 'policy_class': 'TEXT',
        })
    from .web_grants import SCHEMA as GRANT_SCHEMA
    db.executescript(GRANT_SCHEMA)
    db.executescript(RECONFIRM_SCHEMA)
    with db:
        db.execute('BEGIN IMMEDIATE')
        # Additive migration: reconfirm_attempts already exists on deployed
        # collectors, so CREATE TABLE IF NOT EXISTS alone would not add these.
        _add_columns(db, 'reconfirm_attempts', {'model_attempt_id': 'INTEGER', 'success_key': 'TEXT'})
    db.executescript(revocations.SCHEMA)
    os.chmod(path, 0o600)
    return db


def _migrate(db):
    """Add metadata without relabeling existing claim evidence."""
    _add_columns(db, 'claims', {
        'evidence_origin': 'TEXT', 'evidence_role': 'TEXT', 'verbatim_source': 'INTEGER',
        'locator_json': 'TEXT', 'extraction_method': 'TEXT', 'rules_version': 'TEXT', 'rules_input_hash': 'TEXT',
    })
    receipt_columns = {
        'final_url': 'TEXT', 'authorization_json': 'TEXT', 'hash_version': 'TEXT',
        'requested_url': 'TEXT', 'venue_id': 'TEXT', 'venue_key': 'TEXT',
        'binding_current': 'INTEGER',
        'identity_mode': 'TEXT',
        'rules_version': 'TEXT',
    }
    new_receipt_keys = _add_columns(db, 'receipts', receipt_columns)
    columns = [r[1] for r in db.execute('PRAGMA table_info(receipts)')]
    if 'storage_scope' not in columns:
        db.execute(SCHEMA.split(';', 1)[0].replace('receipts', 'scoped_receipts'))
        _add_columns(db, 'scoped_receipts', receipt_columns)
        names = ','.join(columns)
        db.execute(f'INSERT INTO scoped_receipts(rowid,{names}) SELECT rowid,{names} FROM receipts')
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='web_receipt_scopes'").fetchone():
            db.execute("""UPDATE scoped_receipts SET storage_scope=(
                SELECT min(scope) FROM web_receipt_scopes s WHERE s.receipt_id=scoped_receipts.receipt_id)
                WHERE receipt_id IN (SELECT receipt_id FROM web_receipt_scopes
                    GROUP BY receipt_id HAVING max(scope='default')=0)""")
        db.execute('DROP TABLE receipts')
        db.execute('ALTER TABLE scoped_receipts RENAME TO receipts')
    if 'requested_url' in new_receipt_keys:
        from .targets import canonical_requested_url
        for row in db.execute("SELECT receipt_id, source_url FROM receipts WHERE source_kind='web'"):
            try:
                url = canonical_requested_url(row['source_url'], testing=True)
            except ValueError:
                continue
            db.execute('UPDATE receipts SET requested_url=? WHERE receipt_id=?', (url, row['receipt_id']))
    db.execute('CREATE INDEX IF NOT EXISTS receipts_by_request ON receipts(source_kind,requested_url,content_hash)')
    db.execute('CREATE INDEX IF NOT EXISTS claims_by_receipt ON claims(receipt_id)')
    db.execute(WEB_TARGET_SCHEMA)
    _add_columns(db, 'web_target_observations', {'identity_mode': 'TEXT'})
    _add_columns(db, 'fact_candidates', {
        'qualification_basis': 'TEXT', 'current_supporting_claim_ids_json': 'TEXT',
    })
    # Inserts after this point must name an origin. Existing NULL rows are not updated.
    db.execute('''
        CREATE TRIGGER IF NOT EXISTS claims_provenance_required
        BEFORE INSERT ON claims
        FOR EACH ROW
        WHEN NEW.evidence_origin IS NULL
          OR NEW.evidence_role IS NULL
          OR NEW.verbatim_source IS NULL
          OR NEW.evidence_origin NOT IN ('web_verbatim', 'operator_summary')
          OR (NEW.evidence_origin = 'web_verbatim' AND NOT (NEW.evidence_role = 'page_span' AND NEW.verbatim_source = 1))
          OR (NEW.evidence_origin = 'operator_summary' AND NOT (NEW.evidence_role = 'summary_span' AND NEW.verbatim_source = 0))
        BEGIN
            SELECT RAISE(ABORT, 'provenance_required');
        END
    ''')
    _migrate_reconciliations(db)
    db.execute('''CREATE TABLE IF NOT EXISTS claim_rule_confirmations (
        claim_id TEXT PRIMARY KEY REFERENCES claims(claim_id),
        rules_version TEXT NOT NULL
    )''')


def _migrate_reconciliations(db):
    schema = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='claim_reconciliations'").fetchone()
    if schema and "'restored'" not in schema['sql']:
        columns = {row['name'] for row in db.execute('PRAGMA table_info(claim_reconciliations)')}
        copy_columns = ['claim_id', 'disposition', 'at', 'source_receipt_id', 'extractor', 'rules_version']
        copy_columns.extend(name for name in ('reconciliation_id', 'reason') if name in columns)
        names = ', '.join(copy_columns)
        db.execute('ALTER TABLE claim_reconciliations RENAME TO old_claim_reconciliations')
        db.execute(RECONCILIATION_TABLE)
        db.execute(f'INSERT INTO claim_reconciliations ({names}) SELECT {names} FROM old_claim_reconciliations')
        db.execute('DROP TABLE old_claim_reconciliations')
    else:
        db.execute(RECONCILIATION_TABLE)
    db.execute(RECONCILIATION_INDEX)
    for trigger in RECONCILIATION_TRIGGERS:
        db.execute(trigger)
    # Keep the audit row and restore any claim it still hides.
    db.execute('''INSERT INTO claim_reconciliations
        (claim_id,disposition,at,source_receipt_id,extractor,reason)
        SELECT x.claim_id,'restored',?,c.receipt_id,'rules','legacy_cross_receipt_supersession'
        FROM claim_reconciliations x JOIN claims c USING (claim_id)
        WHERE x.disposition='superseded' AND x.reason='rules_newer_content'
          AND NOT EXISTS (SELECT 1 FROM claim_reconciliations newer
                          WHERE newer.claim_id=x.claim_id AND newer.reconciliation_id>x.reconciliation_id)
    ''', (kst_now().isoformat(),))


def _add_columns(db, table, columns):
    present = {row[1] for row in db.execute(f'PRAGMA table_info({table})')}
    added = columns.keys() - present
    for name in sorted(added):
        db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {columns[name]}')
    return added


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _block_expiry(row):
    try:
        at = datetime.fromisoformat(row['blocked_at'])
        if (at.utcoffset() is None or row['disposition'] not in _BLOCK_DISPOSITIONS
                or not re.fullmatch(r'[0-9a-f]{64}', row['url_hash'])):
            raise ValueError
        return at + timedelta(days=BLOCK_COOLDOWN_DAYS)
    except (ValueError, TypeError, KeyError, OverflowError):
        raise CollectError('state_corrupt') from None


def _prune_web_target_blocks(db, now):
    # Parse before deleting: malformed state must never silently bypass a hold.
    expired = []
    for row in db.execute('SELECT * FROM web_target_blocks'):
        if _block_expiry(row) <= now and row['disposition'] != 'robots_disallowed':
            expired.append((row['url_hash'],))
    db.executemany('DELETE FROM web_target_blocks WHERE url_hash=?', expired)


def prune_web_target_blocks(db, *, clock=None):
    with db:
        _prune_web_target_blocks(db, kst_now(clock))


def recent_web_target_block(db, url, *, clock=None, testing=False, identity_mode=None):
    from .targets import canonical_requested_url
    key = digest(canonical_requested_url(url, testing=testing, identity_mode=identity_mode))
    row = db.execute('SELECT * FROM web_target_blocks WHERE url_hash=?', (key,)).fetchone()
    if not row or kst_now(clock) >= _block_expiry(row):
        return False
    if row['disposition'] != 'robots_disallowed' or row['policy_class'] != 'non_news':
        return True
    return not db.execute("SELECT 1 FROM web_block_releases WHERE url_hash=? AND blocked_at=?",
                          (key, row['blocked_at'])).fetchone()


def remember_web_target_block(db, url, disposition, *, status, final_url=None, clock=None,
                              testing=False, identity_mode=None):
    """Only per-URL evaluations establish holds; collateral domain stops do not."""
    if disposition not in _BLOCK_DISPOSITIONS or (disposition != 'robots_disallowed' and status is None):
        return
    from .targets import canonical_requested_url
    requested = canonical_requested_url(url, testing=testing, identity_mode=identity_mode)
    effective = None
    if final_url:
        try:
            canonical_requested_url(final_url, testing=testing)
            effective = canonicalize(final_url, preserve_path=True)
        except ValueError:
            pass
    if disposition == 'robots_disallowed' and not effective:
        raise ValueError('robots_effective_url_required')
    host = hostname(effective) if effective else None
    policy_class = ('news' if is_korean_news(effective) else 'non_news') if disposition == 'robots_disallowed' else 'unknown'
    now = kst_now(clock)
    with db:
        _prune_web_target_blocks(db, now)
        db.execute("""INSERT INTO web_target_blocks
                      (url_hash,disposition,blocked_at,requested_url,effective_url,effective_host,policy_class)
                      VALUES (?,?,?,?,?,?,?)
                      ON CONFLICT(url_hash) DO UPDATE SET
                      disposition=excluded.disposition,blocked_at=excluded.blocked_at,
                      requested_url=excluded.requested_url,effective_url=excluded.effective_url,
                      effective_host=excluded.effective_host,policy_class=excluded.policy_class""",
                   (digest(requested), disposition, now.isoformat(), requested, effective, host, policy_class))


def reopen_non_news_robots_holds(history, ledger, state, clock, testing):
    from .targets import canonical_requested_url

    counts = dict(robots_hold_reopened=0, robots_hold_news_kept=0, robots_hold_unresolved=0)
    released = []
    rows = history.execute("""SELECT b.* FROM web_target_blocks b
        WHERE b.disposition='robots_disallowed' AND NOT EXISTS (
            SELECT 1 FROM web_block_releases r WHERE r.url_hash=b.url_hash AND r.blocked_at=b.blocked_at)
    """).fetchall()
    for row in rows:
        if row['policy_class'] == 'news':
            counts['robots_hold_news_kept'] += 1
            continue
        try:
            requested, effective = row['requested_url'], row['effective_url']
            proven = (row['policy_class'] == 'non_news' and bool(row['effective_host'])
                      and bool(requested) and digest(requested) == row['url_hash']
                      and canonical_requested_url(requested, testing=testing)
                      and bool(effective) and hostname(effective) == row['effective_host']
                      and canonical_requested_url(effective, testing=testing)
                      and not is_korean_news(effective))
        except (ValueError, TypeError, UnicodeError):
            proven = False
        if not proven:
            counts['robots_hold_unresolved'] += 1
            continue
        released.append(row)
    if not released:
        return counts

    # Clean both completion stores before recording releases. If interrupted,
    # the next run repeats the cleanup only for still-unreleased blocks.
    urls = {row['requested_url'] for row in released}
    with ledger:
        ledger.executemany("DELETE FROM web_completions WHERE requested_url=? AND disposition='robots_disallowed'",
                           ((url,) for url in urls))
    for url, disposition in tuple(state.data['completed'].items()):
        if disposition != 'robots_disallowed':
            continue
        try:
            canonical = canonical_requested_url(url, testing=testing)
        except ValueError:
            continue
        if url in urls or canonical in urls:
            del state.data['completed'][url]
    state.save()
    stamp = kst_now(clock).isoformat()
    with history:
        history.executemany("""INSERT OR IGNORE INTO web_block_releases
                              VALUES (?,?,?,?,?,'robots_policy_reopened')""",
                            ((row['url_hash'], row['blocked_at'], row['requested_url'], row['effective_url'], stamp)
                             for row in released))
    counts['robots_hold_reopened'] = len(released)
    return counts


def _observation_time(value):
    try:
        at = datetime.fromisoformat(value)
        return at if at.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def remember_web_target_observation(db, url, disposition, *, observed_at, content_hash=None,
                                    testing=False, identity_mode=None, scope=None):
    """Scheduling metadata only; never refresh or relabel historical evidence."""
    from .targets import canonical_requested_url
    key = digest(canonical_requested_url(url, testing=testing, identity_mode=identity_mode))
    at = _observation_time(observed_at)
    if at is None or (content_hash is not None and not _valid_hash(content_hash)):
        raise CollectError('state_corrupt')
    with db:
        if scope and scope != 'default':
            db.execute('INSERT OR REPLACE INTO temporary_web_history VALUES (?,?,?,?,?)',
                       (scope, key, content_hash, disposition, at.isoformat()))
            return
        db.execute('''INSERT INTO web_target_observations
                        (url_hash,content_hash,disposition,observed_at,identity_mode) VALUES (?,?,?,?,?)
                      ON CONFLICT(url_hash) DO UPDATE SET
                        content_hash=excluded.content_hash,disposition=excluded.disposition,
                        observed_at=excluded.observed_at,identity_mode=excluded.identity_mode''',
                   (key, content_hash, disposition, at.isoformat(), identity_mode))


def web_target_history(db, *, clock=None, testing=False, scope='default'):
    """Return last fetch times and unchanged deferrals by canonical URL hash."""
    from .targets import canonical_requested_url
    @cache
    def safe_key(url, identity_mode=None):
        try:
            return digest(canonical_requested_url(url, testing=testing, identity_mode=identity_mode))
        except (ValueError, TypeError, UnicodeError):
            return None

    scheduling = {row['url_hash']: (row['content_hash'], row['disposition'],
                                   _observation_time(row['observed_at']))
                  for row in db.execute('SELECT * FROM web_target_observations')}
    if scope != 'default':
        scheduling.update({r['url_hash']: (r['content_hash'], r['disposition'], _observation_time(r['observed_at']))
                           for r in db.execute('SELECT * FROM temporary_web_history WHERE scope=?', (scope,))})
    history, receipts, applied = {}, {}, set()

    def latest(key, content_hash, disposition, at):
        if key not in history or at >= history[key][2]:
            history[key] = (content_hash, disposition, at)

    for row in db.execute(
            "SELECT source_url,content_hash,disposition,created_at,identity_mode FROM receipts "
            "WHERE source_kind='web' AND (NOT EXISTS (SELECT 1 FROM web_receipt_scopes s "
            "WHERE s.receipt_id=receipts.receipt_id) OR EXISTS (SELECT 1 FROM web_receipt_scopes s "
            "WHERE s.receipt_id=receipts.receipt_id AND s.scope IN ('default',?))) ORDER BY rowid", (scope,)):
        key = safe_key(row['source_url'], row['identity_mode'])
        at = _observation_time(row['created_at'])
        if key is None or at is None or not _valid_hash(row['content_hash']):
            continue
        receipt_key = (key, row['content_hash'])
        if row['disposition'] == 'applied':
            applied.add(receipt_key)
        if key not in scheduling:
            if receipt_key not in receipts or at >= receipts[receipt_key][1]:
                receipts[receipt_key] = (row['disposition'], at)
            latest(key, row['content_hash'], row['disposition'], at)
    for row in db.execute(
            'SELECT requested_url,content_hash,observed_at FROM web_change_observations ORDER BY observed_seq'):
        key = safe_key(row['requested_url'])
        at = _observation_time(row['observed_at'])
        if key is not None and key not in scheduling and at is not None:
            disposition, _ = receipts.get((key, row['content_hash']), (None, None))
            latest(key, row['content_hash'], disposition, at)
    history.update(scheduling)
    now = kst_now(clock)
    last_fetched = {key: at for key, (_, _, at) in history.items() if at is not None and at <= now}
    unchanged = {key for key, (content_hash, disposition, _) in history.items()
                 if key in last_fetched and now - last_fetched[key] < timedelta(days=UNCHANGED_COOLDOWN_DAYS)
                 and (disposition in {'duplicate', 'empty_extraction'}
                      or (disposition == 'applied' and (key, content_hash) in applied))}
    return last_fetched, unchanged


def recent_unchanged_web_targets(db, *, clock=None, testing=False):
    return web_target_history(db, clock=clock, testing=testing)[1]


def web_receipt(db, requested_url, text_hash, legacy_hash=None, *, scope='default'):
    """Find model coverage even if the runtime cache index missed its write."""
    rows = db.execute("""
        SELECT * FROM receipts WHERE storage_scope=? AND source_kind='web' AND requested_url=? AND
         ((content_hash=? AND hash_version=?) OR
          (content_hash IN (?,?) AND hash_version IS NULL))
        AND disposition IN ('applied','empty_extraction')
        ORDER BY hash_version IS NULL, rowid
        LIMIT 1
        """, (scope, requested_url, text_hash, FULL_HASH_VERSION, legacy_hash, text_hash))
    return rows.fetchone()


def stored_receipt(db, kind, url, text_hash, *, scope='default'):
    """Find a receipt by storage identity, including rules-only evidence."""
    return db.execute(
        'SELECT * FROM receipts WHERE storage_scope=? AND source_kind=? AND source_url=? AND content_hash=?',
        (scope, kind, url, text_hash)).fetchone()


def validated_authorization(url, final, authorization, domains, *, testing=False):
    from .config import domain_allowed
    from .targets import canonical_requested_url

    if not isinstance(authorization, dict) or set(authorization) != {
            'source_identity', 'requested_url', 'final_url', 'target_fingerprint'}:
        return None
    try:
        requested = canonical_requested_url(url, testing=testing)
        final = canonical_requested_url(final, testing=testing)
        if (requested == authorization['requested_url'] == authorization['source_identity']
                and final == authorization['final_url'] and _valid_hash(authorization['target_fingerprint'])
                and domain_allowed(requested, domains) and domain_allowed(final, domains)):
            return authorization
    except ValueError:
        pass
    return None


_RULES_VERSION = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+')


def _older_rules_version(version, current):
    return (isinstance(version, str) and _RULES_VERSION.fullmatch(version) is not None
            and isinstance(current, str) and _RULES_VERSION.fullmatch(current) is not None
            and tuple(map(int, version.split('.'))) < tuple(map(int, current.split('.'))))


def _reconcile_rule_claims(db, receipt, kept, *, version, input_hash, complete, seen_at):
    """Reconcile this receipt's history and remove existing claim IDs from kept."""
    if version is None:
        return False
    checked_version = receipt['rules_version']
    stale = _older_rules_version(version, checked_version)
    newer = checked_version is None or _older_rules_version(checked_version, version)
    complete_upgrade = newer and complete
    receipt_id = receipt['receipt_id']
    rows = db.execute('''
        SELECT c.claim_id,c.rules_version,c.rules_input_hash,c.extraction_method,
               x.disposition,x.extractor,p.rules_version AS confirmed_version FROM claims c
        LEFT JOIN claim_rule_confirmations p ON p.claim_id=c.claim_id
        ''' + _LATEST_RECONCILIATION + '''
        WHERE c.receipt_id=?
    ''', (receipt_id,))
    changes, confirmations = [], []
    for claim_id, original_version, original_input, method, disposition, extractor, confirmed_version in rows:
        reproduced = kept.pop(claim_id, None) is not None
        if method != 'rules':
            continue
        if reproduced:
            if _older_rules_version(confirmed_version or original_version, version):
                confirmations.append((claim_id, version))
            if not stale and disposition == 'superseded' and extractor == 'rules':
                changes.append((claim_id, 'restored', seen_at, receipt_id, version, 'rules_claim_reproduced'))
        elif (complete and not stale and input_hash is not None and input_hash == original_input
              and disposition in (None, 'restored') and _older_rules_version(original_version, version)
              and not _older_rules_version(version, confirmed_version)):
            changes.append((claim_id, 'superseded', seen_at, receipt_id, version, 'rules_version_changed'))
    db.executemany('''INSERT INTO claim_rule_confirmations (claim_id,rules_version) VALUES (?,?)
        ON CONFLICT(claim_id) DO UPDATE SET rules_version=excluded.rules_version''', confirmations)
    db.executemany('''INSERT INTO claim_reconciliations
        (claim_id,disposition,at,source_receipt_id,extractor,rules_version,reason)
        VALUES (?,?,?,?,'rules',?,?)''', changes)
    if complete_upgrade:
        db.execute('UPDATE receipts SET rules_version=? WHERE receipt_id=?', (version, receipt_id))
    return complete_upgrade or bool(changes) or (newer and bool(kept))


def _facts_locator(claim):
    offsets = claim.get('locator', {}).get('char_offsets')
    if (not isinstance(offsets, list) or len(offsets) != 2 or
            not all(type(n) is int for n in offsets) or not 0 <= offsets[0] < offsets[1]):
        offsets = None
    return json.dumps({'char_offsets': offsets, 'grounding': {
        'version': 1, 'span_hash': digest(claim['quote']),
        'value_literal': isinstance(claim['value'], str) and claim['value'] in claim['quote']}})


def record(db, *, kind, url, text_hash, disposition, claims, venue_id, venue_key, seen_at,
           clock=None, source_type=None, requested_url=None, final_url=None,
           authorization=None, domains=(), hash_version=None, testing=False, facts_only=False, identity_mode=None,
           grant_scope=None, parent_url=None, rules_complete=True, rules_input_hash=None,
           grounding_rejected=False, refresh=False):
    """Store grounded evidence and return the disposition and newly inserted claim IDs."""
    credentials = secrets()
    if (kind not in ('web', 'instagram') or not _valid_hash(text_hash)
            or (rules_input_hash is not None and not _valid_hash(rules_input_hash))
            or disposition not in ('applied', 'rules_only')):
        raise CollectError('runtime_error')
    if not venue_identity_safe(venue_id, venue_key, credentials):
        raise CollectError('runtime_error')
    if kind == 'web':
        if parent_url and revocations.collection_denial(parent_url):
            return 'binding_changed', []
        from .targets import canonical_requested_url
        try:
            canonical = canonical_requested_url(url, testing=testing, identity_mode=identity_mode)
            if requested_url is not None and requested_url != canonical:
                raise ValueError
            requested_url = canonical
            final_url = canonical_requested_url(final_url, testing=testing, identity_mode=identity_mode) if final_url else None
        except ValueError:
            raise CollectError('runtime_error') from None
        if any(revocations.target_revoked(db, key, grant_scope or 'default')
               for key in (requested_url, final_url, parent_url)):
            return 'binding_changed', []
        authorization = validated_authorization(url, final_url, authorization, domains, testing=testing)
        if hash_version == FULL_HASH_VERSION:
            source_type = 'own_site' if authorization else 'third_party'
    else:
        from .config import canonical_instagram
        canonical_instagram(url)
        if evidence_rejection(url, credentials):
            raise CollectError('runtime_error')
    if source_type is None:
        source_type = 'own_site' if kind == 'web' else 'sns'
    if kind == 'web' and source_type == 'own_site':
        from .config import official_site
        if not official_site(url) or final_url and not official_site(final_url):
            source_type = 'third_party'
    if source_type not in ({'own_site', 'third_party'} if kind == 'web' else {'sns'}):
        raise CollectError('runtime_error')
    auth_json = json.dumps(authorization) if authorization else None
    binding = (venue_id, venue_key, final_url, auth_json, hash_version)
    rules_only = disposition == 'rules_only'
    reconcile_rules = rules_only and kind == 'web'
    db.execute('BEGIN IMMEDIATE')
    try:
        storage_scope = grant_scope or 'default'
        existing = stored_receipt(db, kind, url, text_hash, scope=storage_scope)
        refreshing = (refresh and kind == 'web' and facts_only and not rules_only and authorization
                      and final_url == requested_url and grant_scope == 'default'
                      and hash_version == FULL_HASH_VERSION)
        if existing:
            if kind == 'web' and grant_scope not in (None, 'default') and db.execute(
                    "SELECT 1 FROM web_receipt_scopes WHERE receipt_id=? AND scope='default'",
                    (existing['receipt_id'],)).fetchone() and existing['disposition'] == 'rules_only':
                db.commit()
                return 'binding_changed', []
            if kind == 'web' and (revocations.blocked(db, existing, grant_scope or 'default')
                                  or parent_url and revocations.collection_denial(parent_url)):
                db.commit()
                return 'binding_changed', []
            if authorization and revocations.effective_auth(db, existing, grant_scope or 'default') == authorization:
                binding = (venue_id, venue_key, final_url, existing['authorization_json'], hash_version)
            if refreshing and (existing['disposition'] not in ('applied', 'empty_extraction', 'rules_only')
                               or not existing['binding_current'] or existing['identity_mode'] != identity_mode
                               or existing['requested_url'] != requested_url or not db.execute(
                                   'SELECT 1 FROM web_receipt_scopes WHERE scope=? AND receipt_id=? AND binding_current=1',
                                   (grant_scope, existing['receipt_id'])).fetchone()):
                db.commit()
                return 'binding_changed', []
            if not refreshing and (existing['disposition'] != 'rules_only' or (rules_only and not reconcile_rules)):
                db.commit()
                return 'duplicate', []
            if tuple(existing[key] for key in ('venue_id', 'venue_key', 'final_url',
                                               'authorization_json', 'hash_version')) != binding:
                db.commit()
                return 'binding_changed', []
        identity = ('collector-receipt', kind, url, text_hash)
        if storage_scope != 'default':
            identity += (storage_scope,)
        receipt_id = existing['receipt_id'] if existing else deterministic_id(*identity)
        if not existing and db.execute('SELECT 1 FROM receipts WHERE receipt_id=?', (receipt_id,)).fetchone():
            # A pre-migration temporary receipt may own the historical ID.
            receipt_id = deterministic_id(*identity, storage_scope)
        kept = {}
        for claim in claims:
            field, value, quote = claim['field'], claim['value'], claim['quote']
            if (field not in FIELDS or (hash_version and not valid_claim_value(field, value))
                    or not 0 < len(quote) <= 240
                    or evidence_rejection(quote + '\n' + json.dumps(value, ensure_ascii=False), credentials)):
                grounding_rejected = True
                continue
            claim_id = deterministic_id('collector-claim', receipt_id, field, value)
            kept.setdefault(claim_id, claim)
        if rules_only and not kept and not existing:
            db.commit()
            return 'no_rule_claims', []
        if kind == 'web' and not rules_only and grounding_rejected and not kept:
            db.commit()
            return 'pending_extraction', []
        rules_complete = rules_complete and not grounding_rejected
        rules_version = None
        if reconcile_rules:
            versions = {claim['rules_version'] for claim in kept.values()} or {fields.VERSION}
            if len(versions) == 1:
                version = versions.pop()
                if isinstance(version, str) and _RULES_VERSION.fullmatch(version):
                    rules_version = version
        origin, role, verbatim = _PROVENANCE[kind]
        stored_as = disposition if kept or rules_only else 'empty_extraction'
        if existing and reconcile_rules:
            if not _reconcile_rule_claims(db, existing, kept, version=rules_version,
                                          input_hash=rules_input_hash, complete=rules_complete, seen_at=seen_at):
                db.commit()
                return 'duplicate', []
            stored_as = 'rules_reconciled'
        elif existing:
            prior = list(db.execute('SELECT c.claim_id,c.rules_version,x.disposition,c.extraction_method FROM claims c'
                                    + _LATEST_RECONCILIATION + ' WHERE c.receipt_id=?', (receipt_id,)))
            db.executemany(
                """INSERT INTO claim_reconciliations
                   (claim_id,disposition,at,source_receipt_id,extractor,rules_version)
                   VALUES (?,'model_confirmed',?,?,'model',?)""",
                [(claim_id, seen_at, receipt_id, version) for claim_id, version, latest, method in prior
                 if method == 'rules' and claim_id in kept and latest != 'model_confirmed' and not facts_only])
            if existing['disposition'] == 'rules_only':
                db.execute('UPDATE receipts SET disposition=? WHERE receipt_id=?', (stored_as, receipt_id))
            for claim_id, _, latest, method in prior:
                item = kept.pop(claim_id, None)
                if (refreshing and item and (method == 'model' or latest == 'model_confirmed')
                        and latest != 'superseded'):
                    proof = _facts_locator(item)
                    db.execute('INSERT OR IGNORE INTO verified_observations VALUES (?,?,?)',
                               (claim_id, seen_at, proof))
        else:
            db.execute(
                """INSERT INTO receipts (receipt_id,source_kind,source_url,content_hash,disposition,created_at,
                   requested_url,final_url,authorization_json,hash_version,venue_id,venue_key,binding_current,
                   identity_mode,rules_version,storage_scope)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (receipt_id, kind, url, text_hash, stored_as, kst_now(clock).isoformat(), requested_url,
                 final_url, auth_json, hash_version, venue_id, venue_key, 1 if hash_version else None,
                 identity_mode, rules_version if rules_complete else None, storage_scope))
        if refreshing:
            db.execute('INSERT OR REPLACE INTO evidence_refresh VALUES (?,?,?)',
                       (receipt_id, seen_at, stored_as))
        if grant_scope is not None:
            from .web_grants import record_receipt_scope
            if not record_receipt_scope(db, grant_scope, receipt_id, parent_url):
                db.rollback()
                return 'binding_changed', []
            if existing:
                db.execute('UPDATE receipts SET binding_current=1 WHERE receipt_id=?', (receipt_id,))
        for claim_id, claim in kept.items():
            locator = claim.get('locator', {}).get('char_offsets')
            locator_json = (json.dumps({'char_offsets': locator}) if isinstance(locator, list)
                            and len(locator) == 2 and all(type(n) is int for n in locator)
                            and 0 <= locator[0] < locator[1] else None)
            if facts_only:
                locator_json = _facts_locator(claim)
            db.execute(
                """INSERT INTO claims (
                    claim_id, receipt_id, venue_id, venue_key, field, value_json, quote,
                    source_url, source_kind, source_type, status, rights, rule_id, seen_at,
                    content_hash, evidence_origin, evidence_role, verbatim_source, locator_json,
                    extraction_method, rules_version, rules_input_hash
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (claim_id, receipt_id, venue_id, venue_key, claim['field'],
                 json.dumps(claim['value'], ensure_ascii=False, sort_keys=True), '' if facts_only else claim['quote'],
                 url, kind, source_type, 'source_claim', 'internal_review_only', claim['rule_id'],
                 seen_at, text_hash, origin, role, verbatim, locator_json,
                 'rules' if rules_only else 'model', claim['rules_version'] if rules_only else None,
                 rules_input_hash if reconcile_rules else None))
        db.commit()
        return stored_as, list(kept)
    except Exception:
        db.rollback()
        raise


def read_claims(db, *, receipt_id=None, include_superseded=False):
    """Read stored claims across schemas without relabeling NULL provenance."""
    if not db or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='claims'").fetchone():
        return []
    present = {row[1] for row in db.execute('PRAGMA table_info(receipts)')}
    metadata = ',r.disposition AS receipt_disposition'
    metadata += ''.join(f',r.{name}' for name in ('requested_url', 'final_url', 'authorization_json', 'binding_current')
                        if name in present)
    joins = ' FROM claims c JOIN receipts r ON r.receipt_id=c.receipt_id'
    filters = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='verified_observations'").fetchone():
        joins += ''' LEFT JOIN verified_observations o ON o.claim_id=c.claim_id AND o.observed_at=(
            SELECT max(observed_at) FROM verified_observations WHERE claim_id=c.claim_id AND observed_at>c.seen_at)'''
        metadata += ',o.observed_at,o.locator_json AS verified_locator'
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_receipt_scopes'").fetchone():
        metadata += ''',(SELECT parent_url FROM web_receipt_scopes s WHERE s.receipt_id=r.receipt_id
                              AND s.scope='default' AND s.binding_current=1) AS parent_url,
            EXISTS (SELECT 1 FROM web_receipt_scopes s WHERE s.receipt_id=r.receipt_id)
            AND NOT EXISTS (SELECT 1 FROM web_receipt_scopes s
                WHERE s.receipt_id=r.receipt_id AND s.binding_current=1) AS grants_revoked,
            EXISTS (SELECT 1 FROM web_receipt_scopes s WHERE s.receipt_id=r.receipt_id)
            AND NOT EXISTS (SELECT 1 FROM web_receipt_scopes s
                WHERE s.receipt_id=r.receipt_id AND s.scope='default' AND s.binding_current=1) AS outside_default'''
    reconciliations = {row[1] for row in db.execute('PRAGMA table_info(claim_reconciliations)')}
    if 'reconciliation_id' in reconciliations:
        joins += _LATEST_RECONCILIATION
    elif reconciliations:
        joins += ' LEFT JOIN claim_reconciliations x ON x.claim_id=c.claim_id'
    if reconciliations:
        metadata += ',x.disposition AS reconciliation,x.at AS reconciled_at'
        if not include_superseded:
            filters.append("x.disposition IS NOT 'superseded'")
    query = 'SELECT c.*' + metadata + joins
    args = ()
    if receipt_id is not None:
        filters.append('c.receipt_id=?')
        args = (receipt_id,)
    if filters:
        query += ' WHERE ' + ' AND '.join(filters)
    rows = db.execute(query + ' ORDER BY c.venue_key, c.field, c.seen_at, c.claim_id', args)
    claims = []
    for row in rows:
        row = dict(row)
        for name in ('evidence_origin', 'evidence_role', 'verbatim_source'):
            row.setdefault(name, None)
        verbatim = None if row['verbatim_source'] is None else int(row['verbatim_source'])
        method, reconciliation = row.get('extraction_method'), row.get('reconciliation')
        superseded = reconciliation == 'superseded'
        confirmed = reconciliation == 'model_confirmed'
        policy_revoked = row['source_kind'] == 'web' and revocations.blocked(db, row)
        claims.append({
            'claim_id': row['claim_id'],
            'venue_id': row['venue_id'],
            'venue_key': row['venue_key'],
            'field': row['field'],
            'value': json.loads(row['value_json']),
            'quote': row['quote'],
            'source_url': row['source_url'],
            'source_kind': row['source_kind'],
            'source_type': row['source_type'],
            'status': row['status'],
            'rights': row['rights'],
            'seen_at': row.get('observed_at') or row['seen_at'],
            'content_hash': row['content_hash'],
            'evidence_origin': row['evidence_origin'],
            'evidence_role': row['evidence_role'],
            'verbatim_source': verbatim,
            'original_caption': False,
            'requested_url': row.get('requested_url'),
            'final_url': row.get('final_url'),
            'receipt_id': row['receipt_id'],
            'source_authorization': revocations.effective_auth(db, row),
            'policy_revoked': policy_revoked,
            'outside_default': bool(row.get('outside_default')),
            'binding_current': 0 if policy_revoked or row.get('grants_revoked') else row.get('binding_current'),
            'locator': json.loads(row.get('verified_locator') or row.get('locator_json') or 'null'),
            'receipt_disposition': row['receipt_disposition'],
            'extraction_method': method,
            'rules_version': row.get('rules_version'),
            'reconciliation': reconciliation,
            'confirmed_at': row.get('reconciled_at') if confirmed else None,
            'superseded_at': row.get('reconciled_at') if superseded else None,
            'superseded': superseded,
            'model_confirmed': method in (None, 'model') or confirmed,
        })
    return claims


def reconcile_report(db):
    counts = Counter()
    outdated = 0
    for claim in read_claims(db):
        method, version = claim['extraction_method'], claim['rules_version']
        outdated += method == 'rules' and version != fields.VERSION
        method = method if method in ('rules', 'model') else None
        version = version if isinstance(version, str) and _RULES_VERSION.fullmatch(version) else None
        counts[version, method] += 1
    return {
        'state': 'ok',
        'current_rules_version': fields.VERSION,
        'live_claims': [{'rules_version': version, 'extraction_method': method, 'count': count}
                        for (version, method), count in sorted(
                            counts.items(), key=lambda entry: tuple(value or '' for value in entry[0]))],
        'outdated_live_rules_claims': outdated,
    }


def evidence_report(db):
    """Compatible evidence view; no implicit approvals or persistence."""
    from .promotion import assess
    return assess(read_claims(db), stored_candidates(db),
                  {'approvals': [], 'fingerprint': None}, now=kst_now())


def connect_readonly(directory):
    path = outside(directory) / 'collector.sqlite3'
    try:
        return connect_snapshot(path)
    except FileNotFoundError:
        return None


def connect_snapshot(path):
    """In-memory committed snapshot; even WAL read marks stay untouched.

    A normal mode=ro SQLite connection may create/update -shm. Reading stable
    bytes and replaying committed WAL frames avoids that dry-run side effect.
    See https://sqlite.org/fileformat2.html#walformat (checksums and commits).
    """
    if path.is_symlink() or not path.is_file() and path.exists():
        raise CollectError('state_corrupt')
    image = _readonly_image(path)
    db = sqlite3.connect(':memory:', factory=ClaimConnection)
    db.audit_dir = path.parent.parent / 'active' if path.name == 'collector.sqlite3' else path.parent
    try:
        db.deserialize(image)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        return db
    except BaseException:
        db.close()
        raise


def _readonly_image(path):
    wal_path = path.with_name(path.name + '-wal')
    journal_path = path.with_name(path.name + '-journal')

    def read_optional(file):
        if file.is_symlink():
            raise CollectError('state_corrupt')
        try:
            return file.read_bytes()
        except FileNotFoundError:
            return b''

    for _ in range(3):
        main, wal, journal = path.read_bytes(), read_optional(wal_path), read_optional(journal_path)
        if (main == path.read_bytes() and wal == read_optional(wal_path)
                and journal == read_optional(journal_path)):
            break
    else:
        raise CollectError('state_corrupt')
    # Legacy hot-journal recovery requires a writable operator open, not report.
    if journal[:8] == bytes.fromhex('d9d505f920a163d7'):
        raise CollectError('state_corrupt')
    if len(main) < 100 or main[:16] != b'SQLite format 3\x00':
        raise CollectError('state_corrupt')
    page_size = int.from_bytes(main[16:18], 'big')
    page_size = 65536 if page_size == 1 else page_size
    if page_size < 512 or page_size > 65536 or page_size & (page_size - 1) or len(main) % page_size:
        raise CollectError('state_corrupt')
    image = bytearray(main)
    if wal:
        if len(wal) < 32:
            raise CollectError('state_corrupt')
        magic, version, wal_size = struct.unpack('>III', wal[:12])
        if magic not in (0x377f0682, 0x377f0683) or version != 3007000 or wal_size != page_size:
            raise CollectError('state_corrupt')
        endian = '<' if magic == 0x377f0682 else '>'

        def checksum(data, state=(0, 0)):
            a, b = state
            for x, y in struct.iter_unpack(endian + 'II', data):
                a = (a + x + b) & 0xffffffff
                b = (b + y + a) & 0xffffffff
            return a, b

        state = checksum(wal[:24])
        if state != struct.unpack('>II', wal[24:32]):
            raise CollectError('state_corrupt')
        frames, committed, pages = [], 0, 0
        for offset in range(32, len(wal) - page_size - 23, page_size + 24):
            header = wal[offset:offset+24]
            content = wal[offset+24:offset+24+page_size]
            page, size = struct.unpack('>II', header[:8])
            current = checksum(content, checksum(header[:8], state))
            if header[8:16] != wal[16:24] or current != struct.unpack('>II', header[16:24]):
                break  # Uncommitted tail or frames from a prior WAL generation.
            if page == 0:
                raise CollectError('state_corrupt')
            state = current
            frames.append((page, content))
            if size:
                committed, pages = len(frames), size
        if committed:
            # Bound allocation by actual pages available, including growth frames.
            if pages > len(main)//page_size + committed:
                raise CollectError('state_corrupt')
            image = image[:pages * page_size]
            image.extend(b'\x00' * (pages * page_size - len(image)))
            for page, content in frames[:committed]:
                if page <= pages:
                    image[(page-1)*page_size:page*page_size] = content
    image[18:20] = b'\x01\x01'  # Only the in-memory copy uses rollback mode.
    return bytes(image)


def stored_candidates(db):
    if not db or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_candidates'").fetchone():
        return []
    out = []
    for row in db.execute('SELECT * FROM fact_candidates ORDER BY candidate_id'):
        item = dict(row)
        item['qualifiers'] = json.loads(item.pop('qualifiers_json'))
        item['normalized_value'] = json.loads(item.pop('normalized_value_json'))
        item.setdefault('qualification_basis', None)
        item['current_supporting_claim_ids'] = json.loads(item.pop('current_supporting_claim_ids_json', None) or '[]')
        item['supporting_claim_ids'] = [link[0] for link in db.execute(
            'SELECT claim_id FROM fact_candidate_claims WHERE candidate_id=? ORDER BY claim_id', (item['candidate_id'],))]
        out.append(item)
    return out


_ASSESSMENT_COLUMNS = ('review_state', 'assessment_digest')


def candidate_changed(candidate, stored):
    return any(candidate[key] != stored[key] for key in _ASSESSMENT_COLUMNS)


def persist_candidates(db, candidates, *, at):
    """Caller owns the write transaction and process lock. Links are append only."""
    from .normalize import stable_json
    changed = 0
    differs = ' OR '.join(f'fact_candidates.{key} != excluded.{key}' for key in _ASSESSMENT_COLUMNS)
    for item in candidates:
        params = (item['candidate_id'], item['venue_id'], item['venue_key'], item['field'],
                  stable_json(item['qualifiers']), stable_json(item['normalized_value']),
                  item['normalizer_version'], 'fact_candidate', 'internal_review_only',
                  item['review_state'], item['assessment_digest'], at, at, item['qualification_basis'],
                  stable_json(item['current_supporting_claim_ids']))
        result = db.execute(f'''INSERT INTO fact_candidates (candidate_id,venue_id,venue_key,field,qualifiers_json,
            normalized_value_json,normalizer_version,status,rights,review_state,assessment_digest,
            created_at,changed_at,qualification_basis,current_supporting_claim_ids_json)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(candidate_id) DO UPDATE SET
                review_state=excluded.review_state,
                assessment_digest=excluded.assessment_digest,
                changed_at=excluded.changed_at,
                qualification_basis=excluded.qualification_basis,
                current_supporting_claim_ids_json=excluded.current_supporting_claim_ids_json
            WHERE {differs}''', params)
        changed += result.rowcount
        if result.rowcount:
            from .source_metrics import count
            count('promotion', invalid=any(revocations.revoked(db, 'claim', cid)
                                           for cid in item['current_supporting_claim_ids']))
            item.setdefault('created_at', at)
            item['changed_at'] = at
        for claim_id in item['supporting_claim_ids']:
            db.execute('INSERT OR IGNORE INTO fact_candidate_claims VALUES (?,?)', (item['candidate_id'], claim_id))
    return changed


RECONFIRM_FAILURES = frozenset({
    'quota', 'parse_error', 'grounding_rejected', 'not_found', 'source_unavailable',
    'source_changed', 'interrupted', 'model_unavailable',
})
RECONFIRM_SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence_refresh (
    receipt_id TEXT PRIMARY KEY REFERENCES receipts(receipt_id),
    checked_at TEXT NOT NULL, result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS verified_observations (
    claim_id TEXT NOT NULL REFERENCES claims(claim_id), observed_at TEXT NOT NULL,
    locator_json TEXT NOT NULL, PRIMARY KEY(claim_id, observed_at)
);
CREATE TABLE IF NOT EXISTS reconfirm_attempts (
    attempt_id INTEGER PRIMARY KEY,
    claim_id TEXT NOT NULL REFERENCES claims(claim_id),
    receipt_id TEXT NOT NULL REFERENCES receipts(receipt_id),
    run_id TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
    outcome TEXT NOT NULL CHECK(outcome IN ('reserved','confirmed','mismatch','failed')),
    reason TEXT CHECK(reason IN ('quota','parse_error','grounding_rejected','not_found',
        'source_unavailable','source_changed','interrupted','model_unavailable','value_mismatch')),
    retry_at TEXT, lease_until TEXT
);
CREATE INDEX IF NOT EXISTS reconfirm_claim ON reconfirm_attempts(claim_id,started_at);
CREATE INDEX IF NOT EXISTS reconfirm_day ON reconfirm_attempts(started_at);
CREATE INDEX IF NOT EXISTS reconfirm_finished ON reconfirm_attempts(finished_at);
CREATE UNIQUE INDEX IF NOT EXISTS reconfirm_active ON reconfirm_attempts(claim_id) WHERE outcome='reserved';
"""

# Require this invocation's grant, not merely some other active scope.
_RECONFIRM_ROWS = """
    SELECT c.*,r.requested_url,r.final_url,r.authorization_json,r.identity_mode,s.parent_url,s.scope,
           x.disposition AS latest,a.started_at,a.retry_at,a.outcome,a.reason
    FROM claims c JOIN receipts r USING(receipt_id)
    JOIN web_receipt_scopes s ON s.receipt_id=r.receipt_id
    LEFT JOIN reconfirm_attempts a ON a.attempt_id=(
        SELECT max(attempt_id) FROM reconfirm_attempts WHERE claim_id=c.claim_id)
""" + _LATEST_RECONCILIATION + """
    WHERE s.scope=? AND s.binding_current=1 AND r.binding_current=1
      AND r.hash_version=? AND c.source_kind='web' AND r.source_kind='web'
      AND c.extraction_method='rules' AND c.venue_id=r.venue_id AND c.venue_key=r.venue_key
      AND c.source_url=r.source_url AND c.content_hash=r.content_hash
      AND x.disposition IS NOT 'superseded'
"""


def expire_reconfirm(db, now):
    with db:
        db.execute("""UPDATE reconfirm_attempts SET outcome='failed',reason='interrupted',
                      finished_at=?,lease_until=NULL WHERE outcome='reserved' AND lease_until<=?""",
                   (now.isoformat(), now.isoformat()))


def reconfirm_candidates(db, scope, now):
    rows = db.execute(_RECONFIRM_ROWS + """
        AND x.disposition IS NOT 'model_confirmed' AND (a.outcome IS NOT 'reserved' OR a.lease_until<=?)
        AND (a.retry_at IS NULL OR a.retry_at<=?)""", (scope, FULL_HASH_VERSION, now.isoformat(), now.isoformat()))
    by_key = _confirmed_by_key(db)
    for r in rows:
        if revocations.blocked(db, r, scope):
            continue
        key = success_key_for(dict(r))
        if key is not None and any(cid != r['claim_id'] for cid in by_key.get(key, ())):
            continue  # Same evidence+value already confirmed by another claim.
        yield r


def _confirmed_by_key(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='reconfirm_attempts'").fetchone():
        return {}
    columns = {row[1] for row in db.execute('PRAGMA table_info(reconfirm_attempts)')}
    if 'success_key' not in columns:
        return {}
    by_key = defaultdict(set)
    for cid, key in db.execute(
            "SELECT claim_id, success_key FROM reconfirm_attempts "
            "WHERE outcome='confirmed' AND success_key IS NOT NULL"):
        by_key[key].add(cid)
    return by_key


def _current_attempt(db, claim):
    current = db.execute(_RECONFIRM_ROWS + ' AND c.claim_id=?',
                         (claim['scope'], FULL_HASH_VERSION, claim['claim_id'])).fetchone()
    if current and not revocations.blocked(db, current, claim['scope']) and all(current[k] == claim[k] for k in (
            'receipt_id', 'requested_url', 'source_url', 'final_url', 'authorization_json',
            'parent_url', 'identity_mode', 'venue_id', 'venue_key', 'content_hash', 'value_json', 'field',
            'locator_json', 'quote', 'rules_input_hash', 'rules_version', 'source_type')):
        return current
    return None


def reserve_reconfirm(db, candidates, run_id, now, limit):
    reserved = []
    if limit <= 0:
        return reserved
    with db:
        db.execute('BEGIN IMMEDIATE')
        for claim in candidates:
            row = _current_attempt(db, claim)
            if (not row or row['latest'] == 'model_confirmed' or row['outcome'] == 'reserved'
                    or (row['retry_at'] and row['retry_at'] > now.isoformat())):
                continue
            attempt = db.execute("""INSERT INTO reconfirm_attempts
                (claim_id,receipt_id,run_id,started_at,outcome,lease_until)
                VALUES (?,?,?,?,'reserved',?)""",
                (row['claim_id'], row['receipt_id'], run_id, now.isoformat(),
                 (now + timedelta(minutes=30)).isoformat()))
            reserved.append((attempt.lastrowid, claim))
            if len(reserved) >= limit:
                break
    return reserved


def finish_reconfirm(db, attempt, claim, reason, now, retry_at, *, model_attempt_id=None, success_key=None):
    """Commit immutable confirmation and lease completion together, without page coverage."""
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute("""SELECT 1 FROM reconfirm_attempts WHERE attempt_id=? AND claim_id=?
                            AND receipt_id=? AND outcome='reserved' AND lease_until>?""",
                          (attempt, claim['claim_id'], claim['receipt_id'], now.isoformat())).fetchone():
            return
        current = _current_attempt(db, claim)
        if not current:
            reason, retry_at = 'source_unavailable', now + timedelta(days=1)
        elif current['latest'] == 'model_confirmed':
            reason, retry_at = None, None
        elif reason is None:
            db.execute("""INSERT INTO claim_reconciliations
                (claim_id,disposition,at,source_receipt_id,extractor,rules_version)
                VALUES (?,'model_confirmed',?,?,'model',?)""",
                (claim['claim_id'], now.isoformat(), claim['receipt_id'], current['rules_version']))
        outcome = 'confirmed'
        if reason == 'value_mismatch':
            outcome = 'mismatch'
        elif reason in RECONFIRM_FAILURES:
            outcome = 'failed'
        elif reason is not None:
            raise ValueError('invalid_reconfirm_reason')
        if outcome != 'confirmed':
            success_key = None
        db.execute("""UPDATE reconfirm_attempts SET outcome=?,reason=?,finished_at=?,retry_at=?,
                      lease_until=NULL,model_attempt_id=?,success_key=? WHERE attempt_id=?""",
                   (outcome, reason, now.isoformat(), retry_at.isoformat() if retry_at else None,
                    model_attempt_id, success_key, attempt))


def reconfirm_counts(db, *, bounds=None, run_id=None):
    counts = dict(reconfirm_attempted=0, reconfirm_confirmed=0, reconfirm_mismatch=0,
                  reconfirm_failed_by_reason={})
    if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='reconfirm_attempts'").fetchone():
        return counts
    where = 'finished_at>=? AND finished_at<?' if bounds else 'run_id=? AND finished_at IS NOT NULL'
    for outcome, reason, total in db.execute(
            'SELECT outcome,reason,count(*) FROM reconfirm_attempts WHERE ' + where + ' GROUP BY outcome,reason',
            bounds or (run_id,)):
        counts['reconfirm_attempted'] += total
        if outcome in ('confirmed', 'mismatch'):
            counts['reconfirm_' + outcome] += total
        elif reason in RECONFIRM_FAILURES:
            counts['reconfirm_failed_by_reason'][reason] = total
        else:
            raise ValueError('invalid_reconfirm_outcome')
    return counts


def _canonical_value_json(claim):
    """A separator-stable value serialization shared by receipts and read_claims."""
    value_json = claim.get('value_json')
    if isinstance(value_json, str):
        try:
            return stable_json(json.loads(value_json))
        except (ValueError, TypeError, RecursionError):
            pass
    if 'value' in claim:
        try:
            return stable_json(claim['value'])
        except (ValueError, TypeError, RecursionError):
            pass
    return None


def _value_qualifiers(field, value_json):
    """Qualifiers folded from the value, or an empty canonical object on failure."""
    try:
        value = json.loads(value_json)
    except (ValueError, TypeError, RecursionError):
        return '{}'
    try:
        from .normalize import normalize_value
        result = normalize_value(field, value)
    except (TypeError, ValueError, KeyError, RecursionError):
        return '{}'
    qualifiers = result.get('qualifiers', {}) if result.get('reason') is None else {}
    try:
        return stable_json(qualifiers)
    except (ValueError, TypeError, RecursionError):
        return '{}'


def success_key_for(claim):
    """Dedupe fingerprint: same evidence + value re-verifies only on a change.

    Receipt/claim ids are excluded so a re-collected receipt dedupes, while a
    corrected value (different value_json) or authorization change re-verifies.
    """
    try:
        value_json = _canonical_value_json(claim)
        if not isinstance(value_json, str) or not isinstance(claim.get('field'), str):
            return None
        content = claim.get('content_hash') or claim.get('rules_input_hash')
        if not content:
            return None
        material = (claim['requested_url'], content, claim['field'],
                    _value_qualifiers(claim['field'], value_json), runtime.extractor_version(), value_json)
        return digest(stable_json(material))
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return None


_ATTRIBUTION_BUCKETS = ('authorization', 'model', 'source', 'publication', 'unknown')
# Held end-states can only carry finite retry_at reasons; source_changed always
# quarantines (year-9999) and is classified in the quarantined branch below.
_SOURCE_HELD = frozenset({'source_unavailable', 'not_found'})


def _cohort_attribution(state, reason, binding_current, attempted_before, selected_this_run=False):
    if state == 'confirmed':
        return 'publication'
    if state == 'replaced':
        return 'source'
    if state == 'quarantined':
        # source_changed is an evidence-version change (원문); parse/grounding
        # exhaustion is a model failure. Matches policy_audit._BACKLOG_BUCKETS.
        return 'source' if reason == 'source_changed' else 'model'
    if state == 'held':
        if reason in _SOURCE_HELD:
            return 'source'
        if binding_current == 0:
            return 'authorization'
        return 'model'
    if state == 'unprocessed':
        if binding_current == 0:
            return 'authorization'
        # A claim selected this run (awaiting_model / selected-not-reached) or
        # previously attempted is a model gap; a never-attempted claim with no
        # evidence is a source-text gap.
        return 'source' if not attempted_before and not selected_this_run else 'model'
    if state == 'unconfirmed':
        return 'model'
    return 'unknown'


def reconfirm_cohort(db, cohort_ids, run_id, end_now, *, selected_ids=()):
    """Mutually-exclusive per-run cohort accounting.

    End-state partition (exactly one label per claim, precedence order) and a
    separate run-activity identity. ``cohort_initial`` is the starting
    unconfirmed rules cohort; ``cohort_incoming`` and ``cohort_end_unconfirmed``
    describe new inflow and the period-end unconfirmed population.
    ``selected_ids`` are the claims selected this run, used to attribute
    ``unprocessed`` claims that were selected-but-not-reached to ``model``.
    """
    cohort = list(cohort_ids or ())
    cohort_set = set(cohort)
    selected_set = set(selected_ids or ())
    counts = {
        'cohort_initial': len(cohort),
        'cohort_confirmed': 0, 'cohort_replaced': 0, 'cohort_quarantined': 0,
        'cohort_held': 0, 'cohort_unprocessed': 0, 'cohort_unconfirmed': 0,
        'cohort_remaining': 0, 'cohort_incoming': 0, 'cohort_end_unconfirmed': 0,
        'cohort_attempted': 0, 'cohort_confirmed_attempts': 0, 'cohort_mismatch': 0,
        'cohort_failed_by_reason': {},
        'cohort_attribution': dict.fromkeys(_ATTRIBUTION_BUCKETS, 0),
    }
    claims = {c['claim_id']: c for c in read_claims(db, include_superseded=True)}
    latest = {}
    this_run = set()
    by_key = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='reconfirm_attempts'").fetchone():
        for row in db.execute("""SELECT * FROM reconfirm_attempts WHERE attempt_id IN
                (SELECT max(attempt_id) FROM reconfirm_attempts GROUP BY claim_id)"""):
            latest[row['claim_id']] = row
        if run_id is not None:
            this_run = {cid for (cid,) in db.execute(
                'SELECT DISTINCT claim_id FROM reconfirm_attempts WHERE run_id=?', (run_id,))}
        by_key = _confirmed_by_key(db)
    end = end_now.isoformat()

    def deduped(claim):
        key = success_key_for(claim)
        return key is not None and any(cid != claim['claim_id'] for cid in by_key.get(key, ()))

    for cid in cohort:
        claim = claims.get(cid)
        row = latest.get(cid)
        reason = row['reason'] if row is not None else None
        if claim is None:
            state = 'replaced'
        elif claim.get('superseded'):
            state = 'replaced'
        elif claim.get('model_confirmed') or deduped(claim):
            state = 'confirmed'
        elif row is not None and row['retry_at'] and row['retry_at'].startswith('9999'):
            state = 'quarantined'
        elif row is not None and (row['outcome'] == 'reserved' and row['lease_until'] and row['lease_until'] > end
                                  or row['retry_at'] and row['retry_at'] > end):
            state = 'held'
        elif cid in this_run:
            state = 'unconfirmed'
        else:
            state = 'unprocessed'
        counts['cohort_' + state] += 1
        binding = 1 if claim is None else int(claim.get('binding_current') or 0)
        counts['cohort_attribution'][_cohort_attribution(
            state, reason, binding, row is not None, cid in selected_set)] += 1

    for c in claims.values():
        if c.get('extraction_method') != 'rules' or c['claim_id'] in cohort_set:
            continue
        if not c.get('model_confirmed') and not c.get('superseded'):
            counts['cohort_incoming'] += 1

    if cohort and run_id is not None:
        # Chunk the IN clause to stay under SQLite's variable limit (older
        # builds cap it at 999) for very large backlogs.
        for offset in range(0, len(cohort), 500):
            chunk = cohort[offset:offset + 500]
            placeholders = ','.join('?' for _ in chunk)
            for outcome, reason, total in db.execute(
                    f"SELECT outcome,reason,count(*) FROM reconfirm_attempts WHERE run_id=?"
                    f" AND finished_at IS NOT NULL AND claim_id IN ({placeholders}) GROUP BY outcome,reason",
                    (run_id, *chunk)):
                counts['cohort_attempted'] += total
                if outcome == 'confirmed':
                    counts['cohort_confirmed_attempts'] += total
                elif outcome == 'mismatch':
                    counts['cohort_mismatch'] += total
                elif reason in RECONFIRM_FAILURES:
                    counts['cohort_failed_by_reason'][reason] = \
                        counts['cohort_failed_by_reason'].get(reason, 0) + total
    counts['cohort_remaining'] = (counts['cohort_quarantined'] + counts['cohort_held']
                                  + counts['cohort_unprocessed'] + counts['cohort_unconfirmed'])
    counts['cohort_end_unconfirmed'] = counts['cohort_remaining'] + counts['cohort_incoming']
    return counts
