"""Private scheduled-run evidence. Neither URLs nor model content enter cycle files."""
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
import re
import sqlite3
from uuid import uuid4

from .. import source_revocations as decisions
from ..util.source_policy import collection_denial, POLICY_VERSION
from ..util.timeutil import kst_now
from . import CollectError
from .diagnostic_db import ledger
from .private_io import directory, json_bytes, read_json, replace
from .schedules import JOBS

_CURRENT = ContextVar('source_cycle', default=None)
_INPUTS = ContextVar('source_inputs', default=None)
KINDS = ('http', 'search', 'model_attempts', 'model_inputs', 'children', 'own_site', 'observations',
         'facts', 'baseline', 'promotion', 'publication', 'exposure', 'consumption')
COUNTERS = {f'{prefix}_{kind}' for prefix in ('total', 'violations') for kind in KINDS} | {
    'denied', 'response_denied', 'controls', 'incomplete', 'unresolved', 'ranking', 'extraction', 'reconfirm'}


def count(kind, *urls, invalid=False):
    record = _CURRENT.get()
    if record is None:
        return
    counters = record['counts']
    if kind in KINDS:
        counters['total_' + kind] += 1
        if kind == 'own_site':
            from .config import official_site
            invalid |= any(url and not official_site(url) for url in urls)
        if invalid or any(url and collection_denial(url, rendering=kind == 'http') for url in urls):
            counters['violations_' + kind] += 1
    elif kind in COUNTERS:
        counters[kind] += 1


@contextmanager
def inputs(stage, documents):
    # One group per input, including every redirect endpoint and parent.
    groups = []
    for urls in documents:
        if any(u and collection_denial(u) for u in urls):
            count('denied')
            raise CollectError('source_unavailable')
        groups.append(sorted({decisions.key(u) for u in urls if u}))
    token = _INPUTS.set((stage, groups))
    try:
        yield
    finally:
        _INPUTS.reset(token)


def validate_keys(folder, groups):
    if not groups:
        return
    try:
        _, retired = decisions.snapshot(folder)
        if any(not re.fullmatch('[a-f0-9]{64}', k) or k in retired for group in groups for k in group):
            raise CollectError('source_unavailable')
    except (OSError, sqlite3.Error, ValueError, TypeError):
        raise CollectError('source_unavailable') from None


def checked_inputs(folder):
    groups = (_INPUTS.get() or (None, []))[1]
    validate_keys(folder, groups)
    return groups


def model_attempt(attempt):
    record = _CURRENT.get()
    if record is None:
        return
    stage, groups = _INPUTS.get() or (None, [])
    if not groups or not all(groups):
        count('unresolved')
    record['attempts'][str(attempt)] = groups
    count('model_attempts')
    if stage:
        count(stage)
    for _ in groups:
        count('model_inputs')


def _attempts(folder, after):
    with ledger(folder / 'collect-runtime.sqlite3') as db:
        if db is None:
            return set()
        if after is None:
            return db.execute('SELECT coalesce(max(attempt_id),0) FROM model_usage').fetchone()[0]
        return {r[0] for r in db.execute("SELECT attempt_id FROM model_usage WHERE kind='completion' AND attempt_id>?", (after,))}


def checkpoint():
    record = _CURRENT.get()
    if record is None:
        return {}
    record['pending'] = True
    return {'source_cycle': record['run_id']}


def finish(folder, job, slot, run_id, request):
    if not run_id:
        return
    if not re.fullmatch('[a-f0-9]{32}', run_id):
        raise ValueError('source_cycle_invalid')
    path = folder / 'source-cycles' / (run_id + '.json')
    record = read_json(path)
    if (record['slot'], record['job'], record['run_id']) != (slot.isoformat(), job, run_id):
        raise ValueError('source_cycle_mismatch')
    if record['pending']:
        record['pending'] = False
        record['request_id'] = request['request_id'] if request else None
        record['counts']['total_exposure'] += int(request is not None)
        replace(path, json_bytes(record))


def cycle(settings, name, clock, run, *, slot=None):
    if name not in JOBS:
        return run()
    root = directory(settings.active_dir / 'source-cycles')
    started = kst_now(clock)
    slot = slot or JOBS[name].latest(started)
    run_id = uuid4().hex
    path = root / (run_id + '.json')
    record = dict(policy_version=POLICY_VERSION, job=name, run_id=run_id, slot=slot.isoformat(),
                  started=started.isoformat(), complete=False, finished=None, pending=False,
                  attempts={}, counts=Counter(dict.fromkeys(COUNTERS, 0)))
    replace(path, json_bytes(record))
    token = _CURRENT.set(record)
    try:
        web = name in ('daily_collect', 'wide_collect')
        before = (_attempts(settings.active_dir, None) or 0) if web else 0
        success = run()
        if web and _attempts(settings.active_dir, before) != set(map(int, record['attempts'])):
            count('incomplete')
        record['complete'] = success is True and not record['counts']['incomplete']
        return success
    finally:
        _CURRENT.reset(token)
        record['finished'] = kst_now(clock).isoformat()
        replace(path, json_bytes(record))


def consumed(folder, requests):
    # A recovered request may be consumed hours after the original payload.
    # Do not mutate the immutable request, generation, or terminal receipt.
    if not (folder / 'source-cycles').is_dir():
        return
    for request in requests:
        rid = request['request_id']
        if not re.fullmatch('[0-9a-f]{64}', rid):
            raise ValueError('request_invalid')
        path = folder / 'source-cycles' / 'consumed' / (rid + '.json')
        if not path.exists():
            replace(path, json_bytes({'policy_version': POLICY_VERSION, 'slot': request['slot']}))


def recent(directory):
    """Compare scheduled slots per job. Duplicate attempts invalidate that slot."""
    cycles = []
    for path in (directory / 'source-cycles').glob('*.json'):
        try:
            row = read_json(path)
            job = row['job']
            slot = datetime.fromisoformat(row['slot'])
            started = datetime.fromisoformat(row['started'])
            finished = datetime.fromisoformat(row['finished']) if row.get('finished') else None
            current = row['policy_version'] == POLICY_VERSION
            ok = (current and row['complete'] is True and row['pending'] is False and bool(finished)
                  and row['run_id'] == path.stem and JOBS[job].latest(slot) == slot
                  and started.tzinfo is not None and finished >= started >= slot)
            counts = row.get('counts')
            if not isinstance(counts, dict) or counts.keys() != COUNTERS or any(
                    type(v) is not int or v < 0 for v in counts.values()):
                ok, counts = False, None
            attempts = row['attempts']
            ok = (ok and isinstance(attempts, dict)
                  and re.fullmatch('[a-f0-9]{32}', path.stem) is not None
                  and len(attempts) == counts['total_model_attempts']
                  and sum(counts[k] for k in ('ranking', 'extraction', 'reconfirm')) == len(attempts)
                  and all(attempt.isdecimal() and isinstance(groups, list) and groups
                          and all(isinstance(group, list) and group and
                                  all(re.fullmatch('[a-f0-9]{64}', key) for key in group)
                                  for group in groups)
                          for attempt, groups in attempts.items())
                  and sum(map(len, attempts.values())) == counts['total_model_inputs'])
            if rid := row.get('request_id'):
                if not re.fullmatch('[0-9a-f]{64}', rid):
                    raise ValueError
                marker = directory / 'source-cycles' / 'consumed' / (rid + '.json')
                consumed_ok = marker.is_file() and read_json(marker) == {
                    'slot': row['slot'], 'policy_version': POLICY_VERSION}
                ok = ok and consumed_ok and counts['total_publication'] == counts['total_exposure'] == 1
                if ok:
                    counts['total_consumption'] = 1
            elif ok and (counts['total_publication'] or counts['total_exposure']):
                ok = False
            control = 'total_facts' if job == 'twin' else 'total_http'
            cycles.append(dict(job=job, slot=slot.isoformat(), complete=ok, policy_current=current,
                               counts=counts, normal=ok and not counts['incomplete'] and not counts['unresolved']
                               and counts['controls'] > 0 and counts[control] > 0 and not any(
                                   counts['violations_' + k] for k in KINDS)))
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            return [{'complete': False, 'normal': False, 'two_consecutive': False}]
    results = []
    for job, schedule in JOBS.items():
        rows = sorted((c for c in cycles if c['job'] == job), key=lambda c: c['slot'], reverse=True)
        if not rows:
            continue
        prior = schedule.latest(datetime.fromisoformat(rows[0]['slot']) - timedelta(seconds=1))
        passed = (len(rows) >= 2 and rows[1]['slot'] == prior.isoformat() and all(r['normal'] for r in rows[:2])
                  and (len(rows) == 2 or rows[2]['slot'] != rows[1]['slot']))
        results.extend(dict(r, two_consecutive=passed) for r in rows[:2])
    return results
