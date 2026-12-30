"""Offline, key-only lineage on operator-supplied snapshots. Never open a writable DB."""
from collections import Counter, defaultdict, deque
from hashlib import sha256
import json
import sqlite3

from ..discover import listings
from ..util.source_policy import POLICY_VERSION, normalized_host, collection_denial, search_denied
from ..util.urls import task_targets
from . import CollectError
from .config import official_site
from .diagnostic_db import ledger
from .ground import offline_diagnostics


def source_key(value):
    return sha256(('source:' + normalized_host(value)).encode()).hexdigest()


def reasons(values, *, official=False, directories=()):
    result = set()
    for value in values:
        if not value:
            continue
        host = normalized_host(value)
        reason = collection_denial(value)
        if not reason and official and not official_site(
                value if '://' in value else 'https://' + host, directories=directories):
            reason = 'shared_host'
        if reason:
            result.add((source_key(value) if host else 'unresolved', reason))
    return result


def task_lineage(db, retired=()):
    """Propagate multiple source keys down edges, including cycles. Never inspect free text."""
    sources = {sid: reasons([domain, url]) for sid, domain, url in db.execute(
        'SELECT source_id,domain,url FROM sources')}
    affected, children, states = defaultdict(set), defaultdict(list), {}
    from ..source_revocations import key
    checkpoints = defaultdict(list)
    for tid, url, canonical, parent in db.execute("""SELECT c.task_id,r.url,r.canonical_url,r.parent_url
            FROM run_checkpoints c JOIN raw_documents r ON r.raw_id=c.cursor
            WHERE c.kind LIKE 'fetched:%'"""):
        checkpoints[tid].extend((url, canonical, parent))
    unresolved = set()
    for row in db.execute('SELECT * FROM tasks'):
        row = dict(row)
        tid = row['task_id']
        states[tid] = row['state']
        try:
            payload = json.loads(row.get('payload') or '{}')
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            unresolved.add(tid)
            payload = {}
        links = [*task_targets(row.get('kind'), row.get('url'), payload), row.get('domain'),
                 row.get('parent_url'), payload.get('domain'), payload.get('target_domain')]
        links.extend(checkpoints[tid])
        for url in links:
            if url and key(url) in retired:
                affected[tid].update(retired[key(url)])
        parent = row.get('parent_task_id') or payload.get('parent_task_id')
        if isinstance(parent, str):
            children[parent].append(tid)
        affected[tid].update(sources.get(row.get('source_id'), ()))
        affected[tid].update(reasons(links))
        if payload.get('target') == 'instagram_handle' or search_denied(payload.get('query', '')):
            affected[tid].add(('unresolved', 'denied_search'))
        if not any(normalized_host(link) for link in links) and row.get('source_id') not in sources:
            unresolved.add(tid)
        else:
            unresolved.discard(tid)
    pending = deque(tid for tid, keys in affected.items() if keys or tid not in unresolved)
    while pending:
        parent = pending.popleft()
        for tid in children[parent]:
            if affected[parent] - affected[tid] or (parent not in unresolved and tid in unresolved):
                affected[tid].update(affected[parent])
                if parent not in unresolved:
                    unresolved.discard(tid)
                pending.append(tid)
    return {k: v for k, v in affected.items() if v}, states, unresolved


# Child table, identity, parent relationships. Order is significant.
_TABLES = {
    'active': [
        ('sources', 'source_id', {}),
        ('seed_venues', 'seed_venue_id', {}),
        ('seed_domains', 'seed_domain_id', {}),
        ('seed_candidate_sources', 'record_key', {}),
        ('raw_documents', 'raw_id', {'source_id': 'sources', 'task_id': 'tasks'}),
        ('observations', 'obs_id', {'raw_id': 'raw_documents'}),
        ('confirmations', 'confirmation_id', {'obs_id': 'observations'}),
        ('venue_fields', 'vf_id', {'obs_id': 'observations'}),
        ('failures', 'failure_id', {'task_id': 'tasks'}),
        ('run_checkpoints', 'checkpoint_id', {'task_id': 'tasks'}),
    ],
    'collector': [
        ('receipts', 'receipt_id', {}),
        ('claims', 'claim_id', {'receipt_id': 'receipts'}),
        ('web_receipt_scopes', 'receipt_id scope', {'receipt_id': 'receipts'}),
        ('inventory_retirements', 'scope receipt_id', {'receipt_id': 'receipts'}),
        ('binding_transitions', 'receipt_id scope prior_hash', {'receipt_id': 'receipts'}),
        ('web_search_grants', 'scope grant_id', {}),
        ('web_target_blocks', 'url_hash', {}),
        ('verified_observations', 'claim_id observed_at', {'claim_id': 'claims'}),
        ('reconfirm_attempts', 'attempt_id', {'receipt_id': 'receipts', 'claim_id': 'claims'}),
        ('fact_candidate_claims', 'candidate_id claim_id', {'claim_id': 'claims'}),
        ('fact_candidates', 'candidate_id', {'candidate_id': '_candidate_support'}),
        ('web_change_evidence', 'observation_id receipt_id value_key', {'receipt_id': 'receipts', 'claim_id': 'claims'}),
        ('web_change_observations', 'observation_id', {'observation_id': '_evidence'}),
        ('web_change_baselines', 'venue_id venue_key field qualifier_key source_identity target_fingerprint',
         {'source_claim_id': 'claims', 'source_observation_id': 'web_change_observations'}),
        ('web_change_events', 'change_id', {'predecessor_claim_id': 'claims',
         'old_observation_id': 'web_change_observations', 'predecessor_observation_id': 'web_change_observations',
         'new_observation_id': 'web_change_observations'}),
        ('publication_evidence', 'request_id change_id', {'change_id': 'web_change_events'}),
        ('publication_revocations', 'request_id generation_digest change_id', {'change_id': 'web_change_events'}),
    ],
    'runtime': [
        ('extraction_cache', 'source_kind requested_url content_hash', {'receipt_id': 'receipts'}),
        ('web_completions', 'day requested_url', {}),
        ('extraction_retries', 'requested_url venue_id venue_key', {}),
    ],
    'twin': [('source_holds', 'origin_ref', {}),
             ('work_items', 'item_id', {'item_id': 'raw_documents'}),
             ('candidate_branches', 'subject_ref', {}),
             ('candidates', 'cand_id', {'origin_ref': 'observations', 'item_id': 'work_items'}),
             ('facts', 'fact_id', {'origin_ref': 'observations'})],
}
_LINKS = ('url', 'canonical_url', 'website', 'source_url', 'parent_url', 'requested_url', 'final_url',
          'fetch_url', 'source_identity', 'effective_url', 'domain')
_OPTIONAL = {'binding_transitions', 'publication_evidence', 'web_change_evidence', 'publication_revocations',
             'source_holds'}
_GROUPS = {'fact_candidate_claims': '_candidate_support', 'web_change_evidence': '_evidence',
           'publication_revocations': '_revoked_requests'}


def _scan(db, store, index, directories, states):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if store == 'active':
        impacted, task_states, unresolved = task_lineage(db, index['_targets'])
        index['tasks'].update(impacted)
        states.update({('tasks', tid): state for tid, state in task_states.items() if tid in impacted})
        index['unresolved_tasks'].update({tid: {('unresolved', 'unresolved')} for tid in unresolved})
    if store == 'collector' and 'source_revocations' in tables:
        subjects = {'receipt': 'receipts', 'claim': 'claims', 'observation': 'web_change_observations',
                    'event': 'web_change_events'}
        for kind, key, scope in db.execute('SELECT subject_kind,subject_key,scope FROM source_revocations'):
            if kind in subjects:
                index[subjects[kind]].setdefault(key, set()).add(('unresolved', 'policy_revoked'))
            if kind == 'target':
                index['_targets'][key] = {('unresolved', 'policy_revoked')}
            index['revocations'].setdefault((kind, key, scope), {('unresolved', 'policy_revoked')})
    for table, identity, parents in _TABLES[store]:
        if table in _OPTIONAL and table not in tables:
            continue
        bucket = index[table]
        columns = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
        keys = identity.split()
        if store == 'runtime' and 'scope' in columns:
            keys.append('scope')
        keep = columns & {*keys, *parents, *_LINKS, 'state', 'source_type', 'source_kind', 'official',
                          'venue_id', 'venue_key', 'retry_state', 'review_state', 'outcome',
                          'authorization_json', 'urls_json', 'cursor', 'binding_current', 'processed',
                          'locator', 'label_status', 'valid_to', 'effective_to', 'verdict', 'resolution', 'status'}
        if not set(keys) <= columns:
            raise ValueError('incomplete_schema')
        for row in db.execute(f"SELECT {','.join(sorted(keep))} FROM {table}"):
            row = dict(row)
            if row.get('source_kind') == 'instagram':
                continue
            if row.get('effective_to') or row.get('valid_to'):
                continue
            key = tuple(row[k] for k in keys) if len(keys) > 1 else row[keys[0]]
            urls = [row.get(k) for k in _LINKS]
            if row.get('authorization_json'):
                auth = json.loads(row['authorization_json'])
                if not isinstance(auth, dict):
                    raise ValueError('invalid_authorization')
                urls.extend(auth.get(k) for k in _LINKS)
            if row.get('urls_json'):
                granted = json.loads(row['urls_json'])
                if not isinstance(granted, list):
                    raise ValueError('invalid_grant')
                urls.extend(granted)
            if row.get('cursor'):
                try:
                    cursor = json.loads(row['cursor'])
                    if isinstance(cursor, dict):
                        urls.extend(cursor.get(k) for k in _LINKS)
                except ValueError:
                    pass
            own = (row.get('source_type') in ('own_site', 'official_directory') or row.get('official')
                   or row.get('authorization_json') or table in ('seed_venues', 'seed_domains', 'web_change_observations',
                                                                 'web_change_events', 'web_change_baselines'))
            hits = reasons(urls, official=own, directories=directories)
            if table == 'observations' and own:
                from ..extract.validation import stored_validation
                if (stored_validation(db, row) or {}).get('reason'):
                    hits.add((source_key(row.get('source_url')), 'attribution_unconfirmed'))
            if table in ('source_holds', 'publication_revocations'):
                hits.add(('unresolved', 'policy_revoked'))
            if index.get('_targets'):
                from .revocations import target_key
                for url in urls:
                    if url:
                        hits.update(index['_targets'].get(target_key(url), ()))
            for field, parent in parents.items():
                hits.update(index[parent].get(row.get(field), ()))
            if table == 'receipts':
                hits.update(bucket.get(key, ()))
                if hits and row.get('requested_url'):
                    target = row['requested_url'], row.get('venue_id'), row.get('venue_key')
                    index['_requests'].setdefault(target, set()).update(hits)
                    index['_urls'].setdefault(target[0], set()).update(hits)
            elif table == 'extraction_retries':
                hits.update(index['_requests'].get(key[:3], ()))
                hits.update(index['_urls'].get(row.get('parent_url'), ()))
            elif table == 'web_completions':
                hits.update(index['_urls'].get(row.get('requested_url'), ()))
            if hits:
                bucket.setdefault(key, set()).update(hits)
                if table in _GROUPS:
                    index[_GROUPS[table]].setdefault(key[0], set()).update(hits)
                state = row.get('state') or row.get('retry_state') or row.get('review_state') or row.get('outcome')
                state = state or row.get('verdict') or row.get('resolution') or row.get('status')
                if 'binding_current' in row:
                    state = 'active' if row['binding_current'] else 'inactive'
                if 'processed' in row:
                    state = {0: 'pending', 1: 'done', 2: 'inactive'}.get(row['processed'])
                states[table, key] = state


def _pending(root, index):
    """Follow exposed requests and completion checkpoints from before the upgrade."""
    from .handoff import Outbox
    from .private_io import read_json
    box = Outbox(root)
    terminal = set()
    for path in box.receipts.glob('*/*/*.json'):
        receipt = read_json(path)
        if receipt['request_id'] != path.parent.name:
            raise ValueError('invalid_receipt')
        if receipt['status'] in ('deployed', 'no_change') or receipt.get('reason') in (
                'request_invalid', 'generation_invalid', 'publication_revoked'):
            terminal.add((receipt['request_id'], receipt['generation_digest']))
    for kind, paths in (('requests', box.requests.glob('*.json')),
                        ('completion_checkpoints', (root / 'stamps').glob('*.completion.json'))):
        for path in paths:
            if path.is_symlink() or path.stat().st_size > 4_000_000:
                raise ValueError('invalid_request')
            row = read_json(path)
            request = row if kind == 'requests' else row['request']
            if request is None:
                continue
            box.validate_request(request)
            if (request['request_id'], request['generation_digest']) in terminal:
                continue
            if box.verify_generation(request['generation_digest']) != request['change_ids']:
                raise ValueError('request_generation_mismatch')
            hits = set()
            for cid in request['change_ids']:
                hits.update(index['web_change_events'].get(cid, ()))
            hits.update(index['_revoked_requests'].get(request['request_id'], ()))
            if hits:
                index[kind][request['request_id']] = hits
                index['generations'][request['generation_digest']] = hits


def inputs(settings, directories, *, policies=(), targets=(), linux=None, seeds=None):
    from .promotion_policy import load_policy
    from .targets import parse_targets
    checks = []
    def add(kind, path, read):
        try:
            if path.is_symlink() or path.stat().st_size > 4_000_000:
                raise ValueError
            kept, retired, review = read(path)
            checks.append(dict(kind=kind, valid=kept + retired + review, retained=kept,
                               retired=retired, review=review, invalid=0))
        except (CollectError, ValueError, OSError, TypeError, AttributeError, KeyError, RecursionError):
            checks.append(dict(kind=kind, invalid=1))

    def policy(path):
        from ..util.timeutil import Clock, kst_now
        data = load_policy(path, today=kst_now(Clock()).date())
        review = sum(1 for row in data['approvals'] if row['source_kind'] == 'web' and not row.get('review_only')
                     and not official_site(row['source_url'], directories=directories))
        return len(data['approvals']) - review, data['retired'], review

    def classify(urls):
        counts = Counter('retired' if collection_denial(u) else 'review'
                         if not official_site(u, directories=directories) else 'retained' for u in urls)
        return counts['retained'], counts['retired'], counts['review']

    def manual(path):
        return classify(u for t in parse_targets(path, testing=False, historical=True) for u in t['urls'])

    for name, extra, read in [('promotion_policy', policies, policy), ('web_targets', targets, manual),
                              ('web_targets.before-policy', (), manual)]:
        default = settings.data_dir / (name + '.json')
        for path in ([default] if default.exists() else []) + list(extra):
            add(name, path, read)
    def plan(path):
        from .plan import _read, validate_plan
        data = _read(path)
        if not validate_plan(data, path.stem):
            raise ValueError('invalid_plan')
        return classify(u for t in data['web_targets'] for u in t['urls'])

    for path in sorted((settings.data_dir / 'plans').glob('????-??-??.json')):
        add('plan', path, plan)
    if linux:
        from crawler.config import inventory_urls
        add('linux', linux, lambda p: classify(inventory_urls(p)))
    if seeds:
        def approved_seeds(path):
            from .private_io import read_json
            urls = read_json(path)
            if isinstance(urls, dict):
                urls = urls['seeds']
            if not isinstance(urls, list) or any(not isinstance(u, str) or not normalized_host(u)
                                                or not u.startswith('https://') for u in urls):
                raise ValueError('invalid_seeds')
            return classify(urls)
        add('seeds', seeds, approved_seeds)
    return checks


def report(settings, **options):
    from .source_metrics import recent
    index, states, unavailable = defaultdict(dict), {}, []
    directories = set()
    paths = {'active': settings.active_dir / 'active.sqlite3', 'collector': settings.data_dir / 'collector.sqlite3',
             'runtime': settings.active_dir / 'collect-runtime.sqlite3', 'twin': settings.twin_dir / 'twin.sqlite3'}
    with offline_diagnostics():
        from ..source_revocations import snapshot
        try:
            _, retired = snapshot(settings.active_dir)
            for key in retired:
                index['_targets'][key] = {(key, 'policy_revoked')}
        except (OSError, sqlite3.Error):
            unavailable.append('source_decisions')
        for store, path in paths.items():
            try:
                with ledger(path, seconds=30) as db:
                    if db is None:
                        raise ValueError
                    if store == 'active':
                        directories = listings.snapshot(db)
                    _scan(db, store, index, directories, states)
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
                unavailable.append(store)
                for name, _, _ in _TABLES[store]:
                    index.pop(name, None)
        if 'collector' not in unavailable:
            try:
                _pending(settings.data_dir.parent, index)
            except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError):
                unavailable.append('publication')
        checks = inputs(settings, directories, **options)
    if any(c['invalid'] for c in checks):
        unavailable.append('inputs')
    index = {k: v for k, v in index.items() if not k.startswith('_')}
    counts = Counter()
    for table, entries in index.items():
        for key, affected in entries.items():
            state = states.get((table, key))
            status = state if state in (
                'running', 'pending', 'dead', 'done', 'failed', 'active', 'inactive', 'needs_rebaseline',
                'accepted', 'rejected', 'promoted', 'duplicate', 'resolved', 'evidence_hold', 'reserved', 'confirmed', 'quarantined', 'review', 'cooldown') else 'affected'
            for source, reason in affected:
                counts[source, reason, table, status] += 1
    return dict(state='incomplete' if unavailable else 'ok', incomplete=unavailable, policy_version=POLICY_VERSION,
                historical={'observations': 75, 'crawl_tasks': 851}, inputs=checks,
                unique={k: len(v) for k, v in index.items() if v or not unavailable},
                overlapping_reasons=True, by_source=[dict(source_key=k, reason=r, kind=t, status=s, count=count)
                    for (k, r, t, s), count in sorted(counts.items())],
                cycles=recent(settings.active_dir))
