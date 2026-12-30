"""Durable collector accounting and work metadata. No provider or page bodies."""
import logging
import math
import os
import stat
import sqlite3
from datetime import timedelta

from hanset_active.util.timeutil import kst_now

from . import CollectError, ModelInvalid, private_io
from .config import outside

PROVIDERS = ('deepseek', 'qwen', 'codex', 'glm')
_USAGE_COLUMNS = {
    'channel': 'TEXT',
    'invalid_reason': 'TEXT',
    'fence_recovered': 'INTEGER',
    'split_child': 'INTEGER',
    'isolated_items': 'INTEGER',
    'estimated_output_tokens': 'INTEGER',
    'cached_input_tokens': 'INTEGER',
    'cache_write_input_tokens': 'INTEGER',
    'reasoning_output_tokens': 'INTEGER',
    'exported': 'INTEGER NOT NULL DEFAULT 0',
}

_RETRY_COLUMNS = {
    'identity_mode': 'TEXT',
    'failures': 'INTEGER NOT NULL DEFAULT 0',
    'first_failed_at': 'TEXT',
    'last_failed_at': 'TEXT',
    'extractor_version': 'TEXT',
    'retry_state': "TEXT NOT NULL DEFAULT 'pending'",
}
# Delays are in hours. A further failure quarantines this version of the page.
BACKOFF = {'model_invalid': (2, 12, 48), 'model_grounding_rejected': (12, 48)}
BINDING_CHANGED = 'source_binding_changed'

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS provider_health (
    provider TEXT PRIMARY KEY, observed_at TEXT NOT NULL, outcome TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS model_usage (
    attempt_id INTEGER PRIMARY KEY, provider TEXT NOT NULL, model TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('completion','probe')),
    dispatched_at TEXT NOT NULL, outcome TEXT NOT NULL, input_chars INTEGER NOT NULL,
    max_output_tokens INTEGER NOT NULL, prompt_tokens INTEGER, completion_tokens INTEGER,
    cost_basis TEXT NOT NULL DEFAULT 'unknown', cost_amount REAL, cost_currency TEXT
);
CREATE TABLE IF NOT EXISTS extraction_cache (
    source_kind TEXT NOT NULL, requested_url TEXT NOT NULL, content_hash TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'default', PRIMARY KEY (scope, source_kind, requested_url, content_hash)
);
CREATE TABLE IF NOT EXISTS web_completions (
    day TEXT NOT NULL, requested_url TEXT NOT NULL, disposition TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'default', PRIMARY KEY (scope, day, requested_url)
);
CREATE TABLE IF NOT EXISTS extraction_retries (
    requested_url TEXT NOT NULL, venue_id TEXT NOT NULL, venue_key TEXT NOT NULL,
    content_hash TEXT, reason TEXT NOT NULL, retry_at TEXT NOT NULL,
    parent_url TEXT, fetch_url TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'default', PRIMARY KEY (scope, requested_url, venue_id, venue_key)
);
'''


def connect(directory):
    directory = outside(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / 'collect-runtime.sqlite3'
    if path.is_symlink():
        raise CollectError('state_corrupt')
    db = sqlite3.connect(path, timeout=30)
    try:
        os.chmod(path, 0o600)
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript(_SCHEMA)
        with db:
            db.execute('BEGIN IMMEDIATE')
            # Old rows belong to default. Rebuild only work indices whose natural
            # keys lacked a scope. Usage and provider health remain shared.
            for table in ('extraction_retries', 'extraction_cache', 'web_completions'):
                old = [r[1] for r in db.execute(f'PRAGMA table_info({table})')]
                if 'scope' not in old:
                    start = _SCHEMA.index(f'CREATE TABLE IF NOT EXISTS {table}')
                    db.execute(f'ALTER TABLE {table} RENAME TO legacy_{table}')
                    db.execute(_SCHEMA[start:_SCHEMA.index(';', start)])
                    if table == 'extraction_retries':
                        for name, definition in _RETRY_COLUMNS.items():
                            db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')
                    columns = ','.join(old)
                    db.execute(f'INSERT INTO {table} ({columns}) SELECT {columns} FROM legacy_{table}')
                    db.execute(f'DROP TABLE legacy_{table}')
            retries = {row[1] for row in db.execute('PRAGMA table_info(extraction_retries)')}
            for name, sql_type in _RETRY_COLUMNS.items():
                if name not in retries:
                    db.execute(f'ALTER TABLE extraction_retries ADD COLUMN {name} {sql_type}')
            columns = {row[1] for row in db.execute('PRAGMA table_info(model_usage)')}
            for name, sql_type in _USAGE_COLUMNS.items():
                if name not in columns:
                    db.execute(f'ALTER TABLE model_usage ADD COLUMN {name} {sql_type}')
            if db.execute('SELECT 1 FROM model_usage LIMIT 1').fetchone() is None:
                _create_usage_index(db)
        return db
    except BaseException:
        db.close()
        raise


def health_observation(db, provider, clock):
    """Return the stored outcome and whether it is in the six-hour health window."""
    at = kst_now(clock)
    row = db.execute('''SELECT outcome, observed_at>? AND observed_at<=?
                         FROM provider_health WHERE provider=?''',
                     ((at - timedelta(hours=6)).isoformat(), at.isoformat(), provider)).fetchone()
    return (row[0], bool(row[1])) if row else (None, False)


def health(db, provider, clock):
    outcome, fresh = health_observation(db, provider, clock)
    return outcome if fresh else None


def remember_health(db, provider, clock, outcome):
    with db:
        db.execute('''INSERT INTO provider_health VALUES (?,?,?)
                      ON CONFLICT(provider) DO UPDATE SET observed_at=excluded.observed_at,
                      outcome=excluded.outcome''', (provider, kst_now(clock).isoformat(), outcome))


def token_count(value):
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def provider_cost(cost, currency):
    if (type(cost) not in (int, float) or not 0 <= cost <= 1e12
            or not math.isfinite(cost) or currency not in ('USD', 'CNY', 'KRW')):
        return None, None
    return cost, currency


def dispatched(db, provider, model, kind, clock, chars, max_output_tokens=0, *, estimated_output_tokens=None):
    return dispatched_at(db, provider, model, kind, kst_now(clock).isoformat(), chars, max_output_tokens,
                         estimated_output_tokens=estimated_output_tokens)


def dispatched_at(db, provider, model, kind, at, chars, max_output_tokens=0, *, estimated_output_tokens=None,
                  on_insert=None):
    with db:
        attempt = db.execute('''INSERT INTO model_usage
            (provider,model,kind,dispatched_at,outcome,input_chars,max_output_tokens,estimated_output_tokens)
            VALUES (?,?,?,?,'dispatched',?,?,?)''',
            (provider, model, kind, at, chars, max_output_tokens, estimated_output_tokens)).lastrowid
        if on_insert is not None:
            on_insert(attempt)
    return attempt


def finished(db, attempt, outcome, *, prompt=None, completion=None, cost=None, currency=None,
             invalid_reason=None, channel=None, fence_recovered=False, split_child=False, isolated_items=0,
             cached_input_tokens=None, cache_write_input_tokens=None, reasoning_output_tokens=None):
    if outcome == 'model_invalid' and invalid_reason not in ModelInvalid.REASONS:
        invalid_reason = 'unknown'
    with db:
        db.execute('''UPDATE model_usage SET outcome=?,prompt_tokens=?,completion_tokens=?,
                      invalid_reason=?,channel=?,fence_recovered=?,split_child=?,isolated_items=?,
                      cost_basis=?,cost_amount=?,cost_currency=?,cached_input_tokens=?,
                      cache_write_input_tokens=?,reasoning_output_tokens=?
                      WHERE attempt_id=? AND outcome='dispatched' ''',
                   (outcome, prompt, completion, invalid_reason, channel, fence_recovered, split_child,
                    isolated_items, 'provider_reported' if cost is not None else 'unknown',
                    cost, currency, cached_input_tokens, cache_write_input_tokens,
                    reasoning_output_tokens, attempt))


def record_codex_usage(db, attempt, *, prompt=None, completion=None, cost=None, currency=None,
                       cached_input_tokens=None, cache_write_input_tokens=None, reasoning_output_tokens=None):
    with db:
        db.execute('''UPDATE model_usage SET prompt_tokens=?,completion_tokens=?,
                      cost_basis=?,cost_amount=?,cost_currency=?,cached_input_tokens=?,
                      cache_write_input_tokens=?,reasoning_output_tokens=?
                      WHERE attempt_id=? AND provider='codex' AND outcome='dispatched' ''',
                   (prompt, completion, 'provider_reported' if cost is not None else 'unknown',
                    cost, currency, cached_input_tokens, cache_write_input_tokens, reasoning_output_tokens, attempt))


_FINISH_CODEX = '''UPDATE model_usage SET outcome=?
                  WHERE attempt_id=? AND provider='codex' AND outcome='dispatched' '''


def finish_codex(db, attempt, outcome):
    with db:
        db.execute(_FINISH_CODEX, (outcome, attempt))


def dispatched_codex_attempts(db):
    rows = db.execute("SELECT attempt_id FROM model_usage WHERE provider='codex' AND outcome='dispatched'")
    return [attempt for (attempt,) in rows]


def interrupt_codex(db, attempts):
    with db:
        db.executemany(_FINISH_CODEX, (('model_interrupted', attempt) for attempt in attempts))


_EXPORT_FIELDS = ('attempt_id', 'provider', 'model', 'kind', 'dispatched_at', 'outcome',
                  'input_chars', 'max_output_tokens', 'estimated_output_tokens', 'prompt_tokens', 'completion_tokens',
                  'cached_input_tokens', 'cache_write_input_tokens', 'reasoning_output_tokens',
                  'cost_basis', 'cost_amount', 'cost_currency')
_EXPORT_SELECT = 'SELECT ' + ','.join(_EXPORT_FIELDS) + " FROM model_usage WHERE outcome!='dispatched'"


def usage_index_ready(db):
    return db.execute("""SELECT 1 FROM sqlite_master
                         WHERE type='index' AND name='model_usage_unexported'""").fetchone() is not None


def _create_usage_index(db):
    db.execute('''CREATE INDEX IF NOT EXISTS model_usage_unexported ON model_usage(attempt_id)
                  WHERE exported=0 AND outcome!='dispatched' ''')


def _usage_line(row):
    entry = dict(zip(_EXPORT_FIELDS, row))
    if entry['estimated_output_tokens'] is None:
        # Preserve the canonical line for existing append journals.
        del entry['estimated_output_tokens']
    elif entry['max_output_tokens'] == 0:
        entry['max_output_tokens'] = None  # SQLite's legacy NOT NULL column uses zero for no limit.
    return private_io.json_bytes(entry)


def _recover_usage_append(db, stream, journal, pending):
    offset, attempt = pending['offset'], pending['attempt_id']
    row = db.execute(_EXPORT_SELECT + ' AND attempt_id=?', (attempt,)).fetchone()
    if row is None or type(offset) is not int or offset < 0 or type(attempt) is not int:
        raise ValueError('usage_journal_invalid')
    data = _usage_line(row)
    if pending['line'] != data.decode():
        raise ValueError('usage_journal_invalid')
    size = stream.seek(0, os.SEEK_END)
    if not offset <= size <= offset + len(data):
        raise ValueError('usage_append_conflict')
    if offset:
        stream.seek(offset - 1)
        if stream.read(1) != b'\n':
            raise ValueError('usage_append_conflict')
    stream.seek(offset)
    prefix = stream.read(len(data))
    if not data.startswith(prefix):
        raise ValueError('usage_append_conflict')
    stream.write(data[len(prefix):])
    stream.flush()
    os.fsync(stream.fileno())
    private_io.sync_directory(journal.parent)
    with db:
        db.execute('UPDATE model_usage SET exported=1 WHERE attempt_id=?', (attempt,))
    journal.unlink()
    private_io.sync_directory(journal.parent)


def export_usage(directory, db, *, limit=None, wait_for_lock=False):
    directory = outside(directory) / 'costs'
    journal = directory / 'usage-append.json'
    unexported = _EXPORT_SELECT + ' AND exported=0'
    first_row = unexported + ' ORDER BY attempt_id LIMIT 1'
    # Legacy ledgers use the primary key to advance through history. Each
    # lookup is read-only, and only the individual append acknowledgement writes.
    next_row = unexported + ' AND attempt_id>? ORDER BY attempt_id LIMIT 1'
    try:
        with private_io.lock(directory / 'usage.lock', blocking=wait_for_lock):
            try:
                pending = private_io.read_json(journal)
                if not isinstance(pending, dict):
                    raise ValueError('usage_journal_invalid')
            except FileNotFoundError:
                pending = None
            row = db.execute(first_row).fetchone() if pending is None else None
            if pending is None and row is None:
                return
            fd = os.open(directory / 'usage.jsonl',
                         os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd, 'r+b') as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError('usage_file_invalid')
                count = 0
                if pending is not None:
                    _recover_usage_append(db, stream, journal, pending)
                    count += 1
                    row = db.execute(first_row).fetchone() if limit is None or count < limit else None
                while row is not None:
                    offset = stream.seek(0, os.SEEK_END)
                    pending = {'attempt_id': row[0], 'offset': offset, 'line': _usage_line(row).decode()}
                    private_io.replace(journal, private_io.json_bytes(pending))
                    _recover_usage_append(db, stream, journal, pending)
                    count += 1
                    row = db.execute(next_row, (row[0],)).fetchone() if limit is None or count < limit else None
    except private_io.Busy:
        pass
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        logging.getLogger(__name__).warning('usage_export_deferred')


def web_completed(db, state, *, testing, scope='default'):
    from .targets import canonical_requested_url

    day = state.data['day']
    imported = []
    for url, disposition in tuple(state.data['completed'].items()) if scope == 'default' else ():
        if url.startswith('https://www.instagram.com/'):
            continue
        try:
            key = canonical_requested_url(url, testing=testing)
        except ValueError:
            continue
        if not disposition.replace('_', '').isalnum():
            disposition = 'error'
        imported.append((day, key, disposition))
        del state.data['completed'][url]
    if imported:
        with db:
            db.executemany('INSERT OR IGNORE INTO web_completions(day,requested_url,disposition) VALUES (?,?,?)', imported)
        state.save()
    return {row[0] for row in db.execute('SELECT requested_url FROM web_completions WHERE day=? AND scope=?', (day, scope))}


def complete_web(db, day, key, disposition, *, venue=None, scope='default'):
    with db:
        db.execute('INSERT OR REPLACE INTO web_completions VALUES (?,?,?,?)', (day, key, disposition, scope))
        # A terminal fetch is not a successful extraction. A different
        # venue cannot clear another venue's retry or source review either.
        where = "requested_url=? AND scope=? AND reason!='source_binding_changed'"
        params = (key, scope)
        if venue:
            where += ' AND venue_id=? AND venue_key=?'
            params += venue
        if disposition not in ('unchanged', 'applied', 'empty_extraction', 'duplicate'):
            where += " AND reason NOT IN ('model_invalid','model_grounding_rejected')"
        db.execute('DELETE FROM extraction_retries WHERE ' + where, params)


def _retry_record(db, row):
    return db.execute('''SELECT reason, content_hash, failures, first_failed_at,
                                extractor_version, retry_state, retry_at
                         FROM extraction_retries WHERE requested_url=? AND venue_id=? AND venue_key=? AND scope=?''',
                      (row['requested_url'], row['venue_id'], row['venue_key'], row.get('grant_scope') or 'default')).fetchone()


def extractor_version():
    from hanset_active.extract import fields
    return 'web-v1/' + fields.VERSION


def retry_hold(db, row, clock):
    """Check after hashing the fresh page. Never expire a binding review by age."""
    prior = _retry_record(db, row)
    if not prior:
        return None
    reason, content, _, _, version, state, retry_at = prior
    if reason == BINDING_CHANGED:
        return 'review'
    if (reason in BACKOFF and content == row['content_hash'] and version == extractor_version()
            and (state == 'quarantined' or retry_at > kst_now(clock).isoformat())):
        return state
    return None


def retry_web(db, row, clock, reason, *, delay=0, immediate_first=False):
    """Keep a failure streak across restart markers and transient fetch errors."""
    from hanset_active.util.urls import canonicalize

    from ..source_revocations import denied
    if denied(db, row.get('url'), row.get('parent_url'), row.get('final_url')):
        return
    fetch_url = canonicalize(row['url'], preserve_path=True)
    now, version = kst_now(clock), extractor_version()
    content = row.get('content_hash')
    state, failures, first, last = 'pending', 0, None, None
    with db:
        prior = _retry_record(db, row)
        if prior:
            old, previous_hash, count, started, previous_version, _, _ = prior
            if reason == 'pending_fetch' or (reason == 'pending_extraction' and previous_hash == content):
                return
            if old == BINDING_CHANGED and reason != BINDING_CHANGED:
                return
            if old in BACKOFF and (reason == 'transport_retry' or (
                    previous_hash == content and previous_version == version
                    and reason not in BACKOFF and reason != BINDING_CHANGED)):
                # Transport/provider outages say nothing about the evidence.
                # Retain the streak. Provider holds are tracked separately.
                return
            # Alternating schema/grounding failures are still a continuous
            # failed extraction streak for this unchanged input.
            related = old == reason or (old in BACKOFF and reason in BACKOFF)
            if related and previous_hash == content and version == previous_version:
                failures, first = count, started
        if reason in BACKOFF or reason == BINDING_CHANGED:
            first, last = first or now.isoformat(), now.isoformat()
            failures += 1
            if reason == BINDING_CHANGED:
                state = 'review'
            elif failures > len(BACKOFF[reason]):
                state = 'quarantined'
            elif failures > 1 or not immediate_first:
                delay = max(delay, BACKOFF[reason][failures - 1] * 3600)
                state = 'cooldown'
        db.execute('''INSERT OR REPLACE INTO extraction_retries
            (requested_url, venue_id, venue_key, content_hash, reason, retry_at, parent_url, fetch_url,
             identity_mode, failures, first_failed_at, last_failed_at, extractor_version, retry_state, scope)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (row['requested_url'], row['venue_id'], row['venue_key'], content, reason,
             (now + timedelta(seconds=delay)).isoformat(), row.get('parent_url'), fetch_url,
             row.get('identity_mode'), failures, first, last, version, state, row.get('grant_scope') or 'default'))


def restore_binding(db, row):
    from .revocations import veto
    from ..source_revocations import denied
    if veto(row) or row.get('policy_revoked') or denied(db, row.get('requested_url'), row.get('final_url'), row.get('parent_url')):
        return
    with db:
        db.execute("""UPDATE extraction_retries SET reason='pending_extraction',retry_state='pending',
                      failures=0,first_failed_at=NULL,last_failed_at=NULL
                      WHERE requested_url=? AND venue_id=? AND venue_key=? AND reason=? AND scope=?""",
                   (row['requested_url'], row['venue_id'], row['venue_key'], BINDING_CHANGED, row.get('grant_scope') or 'default'))
