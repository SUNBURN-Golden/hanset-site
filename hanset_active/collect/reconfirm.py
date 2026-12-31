"""Scheduled, batched verification against freshly guarded web evidence."""
from collections import Counter, defaultdict
from datetime import timedelta
import json
from uuid import uuid4

from hanset_active.config import REPO_ROOT
from hanset_active.util.urls import is_collect_denied
from hanset_active.db import deterministic_id
from hanset_active.util.timeutil import kst_now
from hanset_active.util.urls import is_excluded, registrable_domain

from . import revocations, CollectError, ModelInvalid, published_priority, runtime, store
from .change_feeds import _mapping
from .config import domain_allowed, reconfirm_limits
from .deepseek import Policy, model_only
from .ground import normalize, parse_items, payload_items
from .normalize import stable_json
from .promotion import _identity, revalidate_bindings
from .targets import canonical_requested_url, fetch_url_allowed
from .web_extraction import batches_fit, fragments, page_text

PRIORITY = {'price_day_pass', 'hours', 'closures', 'tattoo_policy', 'foreigner_policy', 'drop_in_available'}
STOPS = {'disabled', 'single_provider_required', 'empty', 'quota',
         'model_unavailable', 'model_budget_exhausted', 'active_body_cap', 'proxy_unavailable'}
# Zero-attempt stops that are a model or config hold, not reconfirm starvation:
# quota / model_unavailable / model_budget_exhausted (model held) and
# disabled / single_provider_required (selected is 0 anyway). Any other stop
# (empty, active_body_cap, proxy_unavailable, or a future stop) means selected
# work existed but no attempt was made, so it warns.
STARVATION_EXEMPT = frozenset({'quota', 'model_unavailable', 'model_budget_exhausted',
                               'disabled', 'single_provider_required'})
PROGRESS = {'selected', 'never_attempted', 'changed_destination', 'changed_content', 'changed_fragment',
            'approved_total', 'approved_blocked', 'approved_gaps', 'approved_due', 'approved_scheduled',
            'approved_fetched', 'approved_refreshed', 'approved_deferred', 'bindings_restored',
            'bindings_rejected', 'reserved', 'cohort_size', 'cohort_remaining', 'cohort_confirmed',
            'incoming_unconfirmed', 'cohort_initial', 'cohort_replaced', 'cohort_quarantined', 'cohort_held',
            'cohort_unprocessed', 'cohort_unconfirmed', 'cohort_incoming', 'cohort_end_unconfirmed',
            'cohort_attempted', 'cohort_confirmed_attempts', 'cohort_mismatch'}
VENUES = REPO_ROOT / 'site/content/venues.json'
STARVED_REASON = 'selected_unprocessed'
COHORT_END_STATES = ('cohort_confirmed', 'cohort_replaced', 'cohort_quarantined', 'cohort_held',
                     'cohort_unprocessed', 'cohort_unconfirmed')
ATTRIBUTION_BUCKETS = frozenset({'authorization', 'model', 'source', 'publication', 'unknown'})


def starved(summary):
    """True when selected work existed but zero attempts were made for a
    non-model/config stop, i.e. reconfirm was starved rather than held."""
    return (summary.get('selected', 0) > 0 and summary.get('reconfirm_attempted', 0) == 0
            and summary.get('stop') not in STARVATION_EXEMPT)


def cohort_valid(summary):
    """Acceptance invariants for one run's cohort accounting (see store.reconfirm_cohort)."""
    initial = summary.get('cohort_initial')
    if not isinstance(initial, int) or initial < 0:
        return False
    if not all(isinstance(summary.get(key), int) and summary[key] >= 0 for key in COHORT_END_STATES):
        return False
    if sum(summary[key] for key in COHORT_END_STATES) != initial:
        return False
    remaining = summary.get('cohort_remaining')
    if not isinstance(remaining, int) or remaining < 0:
        return False
    if remaining != sum(summary[key] for key in ('cohort_quarantined', 'cohort_held',
                                                 'cohort_unprocessed', 'cohort_unconfirmed')):
        return False
    if initial != summary['cohort_confirmed'] + summary['cohort_replaced'] + remaining:
        return False
    attempted = summary.get('cohort_attempted')
    if not isinstance(attempted, int) or attempted < 0:
        return False
    failures = summary.get('cohort_failed_by_reason')
    if (not isinstance(failures, dict) or not all(isinstance(key, str) and isinstance(value, int) and value >= 0
                                                  for key, value in failures.items())):
        return False
    confirmed_attempts = summary.get('cohort_confirmed_attempts')
    mismatch = summary.get('cohort_mismatch')
    if (not isinstance(confirmed_attempts, int) or not isinstance(mismatch, int)
            or confirmed_attempts < 0 or mismatch < 0):
        return False
    if attempted != confirmed_attempts + mismatch + sum(failures.values()):
        return False
    # A claim confirmed this run can be superseded later in the same run
    # (reconfirm runs before bulk extraction), landing in cohort_replaced while
    # its attempt still counts as confirmed. Bound by confirmed + replaced.
    if confirmed_attempts > summary['cohort_confirmed'] + summary['cohort_replaced']:
        return False
    attribution = summary.get('cohort_attribution')
    if (not isinstance(attribution, dict) or not set(attribution) <= ATTRIBUTION_BUCKETS
            or not all(isinstance(value, int) and value >= 0 for value in attribution.values())):
        return False
    return sum(attribution.values()) == initial


def published(directory):
    mapping = _mapping(directory)
    if not mapping:
        return set()
    venues = json.loads(VENUES.read_bytes())
    slugs = Counter()
    for name, row in venues.items():
        if name.startswith('_') or not isinstance(row, dict):
            continue
        country = str(row.get('country') or row.get('country_code') or '').strip().lower()
        if (str(row.get('overseas')).strip().lower() in ('yes', 'true', '1')
                or str(row.get('published')).strip().lower() in ('no', 'false', '0')
                or country not in ('', 'kr', 'kor', 'korea', 'south korea', 'republic of korea', '한국', '대한민국')
                or is_excluded(name, row['slug'])):
            continue
        slugs[row['slug']] += 1
    mapped = Counter(mapping.values())
    return {pair for pair, slug in mapping.items() if slugs[slug] == mapped[slug] == 1}


def excluded(url):
    return is_collect_denied(url)


def holds(ledger, now):
    if ledger is None:
        return set(), set()
    waiting, reviews = set(), set()
    where = " WHERE scope='default'" if any(c[1]=='scope' for c in ledger.execute('PRAGMA table_info(extraction_retries)')) else ''
    for url, vid, key, state, retry_at in ledger.execute(
            'SELECT requested_url,venue_id,venue_key,retry_state,retry_at FROM extraction_retries' + where):
        if state == 'pending' and retry_at > now.isoformat():
            waiting.add((url, vid, key))
        if state == 'review':
            reviews.add((url, vid, key))
    return waiting, reviews


def candidates(db, ledger, grants, targets, jobs, waiting, clock, priority, gaps, *, states=None, approved=()):
    """Read-only selection. Expired leases are reclaimable at the snapshot clock."""
    states = {} if states is None else states
    roots = defaultdict(list)
    for job in jobs:
        if job['dispatchable'] and not excluded(job['url']):
            roots[job['requested_url'], job['venue_id'], job['venue_key']].append(job)
    selected = []
    rows = [dict(row) for row in store.reconfirm_candidates(db, grants.scope, kst_now(clock))
            if row['requested_url'] and row['source_url'] and row['final_url']]
    for row in rows:
        row['source_authorization'] = revocations.effective_auth(db, row, grants.scope)
    revalidate_bindings(rows, targets, testing=grants.testing)
    ambiguous = {(target['venue_id'], target['venue_key']) for target in targets
                 if target.get('manual_identity_ambiguous')}
    for row in rows:
        url, parent = row['requested_url'], row['parent_url']
        venue = row['venue_id'], row['venue_key']
        cid = row['claim_id']
        if not _identity(row) or venue in ambiguous or row.get('binding_current') == 0:
            states[cid] = 'binding_revoked'
            continue
        if excluded(url) or excluded(row['final_url']) or revocations.blocked(db, row, grants.scope):
            continue
        hold = runtime.retry_hold(ledger, row, clock) if ledger is not None else None
        if hold == 'review':
            states[cid] = 'binding_restore_pending' if row['source_authorization'] else 'binding_revoked'
            continue
        if hold == 'quarantined':
            states[cid] = 'grounding_quarantined'
            continue
        if (hold or (url, *venue) in waiting or (db is not None and store.recent_web_target_block(
                db, url, clock=clock, testing=grants.testing, identity_mode=row['identity_mode']))):
            states[cid] = 'retry_pending'
            continue
        if venue in gaps and not all(published_priority.allowed(row, destination, gaps)
                                     for destination in (url, row['source_url'], row['final_url'])):
            continue
        for job in roots[parent or url, *venue]:
            if not grants._matches(row, job) or is_excluded(job['name'], url, row['final_url']):
                continue
            if parent:
                if (not domain_allowed(url, job['domains']) or not fetch_url_allowed(
                        row['source_url'], {registrable_domain(parent)}, testing=grants.testing)):
                    continue
                job = {**job, 'url': row['source_url'], 'source_authorization': None,
                       'parent_url': parent, 'discovered_subpage': True, 'identity_mode': row['identity_mode']}
            if (job['url'] != row['source_url'] or
                    canonical_requested_url(job['url'], testing=grants.testing,
                                            identity_mode=row['identity_mode']) != url):
                continue
            rank = ((url, *venue) not in approved, published_priority.tier(row, gaps), venue not in priority,
                    row['started_at'] or '', row['field'] not in PRIORITY, cid)
            selected.append((rank, {**row, 'job': job}))
            break
    return [claim for _, claim in sorted(selected, key=lambda item: item[0])]


def classify(db, ledger, work, targets, clock, gaps, claims):
    """Partition outstanding claims without expiring leases or dispatching work."""
    now = kst_now(clock)
    states, attempts = {}, {}
    if work and db.execute("SELECT 1 FROM sqlite_master WHERE name='reconfirm_attempts'").fetchone():
        for a in db.execute("""SELECT * FROM reconfirm_attempts WHERE attempt_id IN
                (SELECT max(attempt_id) FROM reconfirm_attempts GROUP BY claim_id)"""):
            cid = a['claim_id']
            attempts[cid] = a['reason'] or a['outcome']
            if a['outcome'] == 'reserved' and a['lease_until'] > now.isoformat():
                states[cid] = 'reserved'
            elif a['retry_at'] and a['retry_at'] > now.isoformat():
                if a['reason'] in ('source_changed', 'value_mismatch'):
                    states[cid] = a['reason']
                elif a['retry_at'].startswith('9999'):
                    states[cid] = 'grounding_quarantined'
                else:
                    states[cid] = 'retry_pending'
        if model_only() and reconfirm_limits():
            waiting, _ = holds(ledger, now)
            selected = candidates(db, ledger, **work, targets=targets, waiting=waiting, clock=clock,
                                  priority=set(), gaps=gaps, states=states)
            states.update((c['claim_id'], 'awaiting_model') for c in selected)
    backlog, latest = Counter(), Counter()
    pending = work['grants'].pending if work else {}
    for claim in claims:
        if claim['extraction_method'] != 'rules' or claim['model_confirmed']:
            continue
        cid = claim['claim_id']
        state = states.get(cid, 'review_required')
        if claim.get('binding_current') == 0:
            key = claim['requested_url'], claim['venue_id'], claim['venue_key']
            state = 'binding_restore_pending' if key in pending and claim['source_authorization'] else 'binding_revoked'
        backlog[state] += 1
        latest[attempts.get(cid, 'never_attempted')] += 1
    return {'rules_backlog': backlog, 'rules_latest_attempt': latest}


def recover(claim, page, changes=None):
    if not page or page['disposition'] != 'ready' or revocations.veto(claim) or revocations.veto(page):
        return [], 'source_unavailable'
    auth = claim['source_authorization']
    if page['final_url'] != claim['final_url'] or auth != page['source_authorization']:
        if changes is not None:
            changes['changed_destination'] += 1
        return [], 'source_changed'
    layout = page_text(page['text'])
    if store.digest(layout.replace('\n', ' ')) != claim['content_hash']:
        if changes is not None:
            changes['changed_content'] += 1
        return [], 'source_changed'
    try:
        documents = list(fragments(layout))
    except CollectError:
        return [], 'source_unavailable'
    if claim['rules_input_hash'] and store.digest(stable_json(documents)) != claim['rules_input_hash']:
        if changes is not None:
            changes['changed_fragment'] += 1
        return [], 'source_changed'
    return documents, None


def locate(claim, documents):
    try:
        locator = json.loads(claim['locator_json'])
        start, end = locator['char_offsets']
        if type(start) is not int or type(end) is not int or not 0 <= start < end:
            return None
        for doc in documents:
            offset = doc['offset']
            if offset <= start < end <= offset + len(doc['text']):
                text = doc['text']
                left, right = start - offset, end - offset
                span = text[left:right]
                if claim['quote'] and normalize(span) != normalize(claim['quote']):
                    return None
                if not claim['quote'] and 'grounding' not in locator:
                    return None
                if 'grounding' in locator:
                    grounding = locator['grounding']
                    # Rule quotes can start or end on a space at the context
                    # limit. quote_pattern strips it when locating the span.
                    starts = [left - 1, left] if left and text[left - 1].isspace() else [left]
                    ends = [right, right + 1] if text[right:right + 1].isspace() else [right]
                    if grounding['version'] != 1 or not any(
                            grounding['span_hash'] == store.digest(text[i:j]) for i in starts for j in ends):
                        return None
                return doc
    except (TypeError, KeyError, ValueError):
        return None


def parse_batch(answer, docs):
    # Fill only missing indexes with invalid entries. The shared validator still
    # rejects duplicates, unknown indexes and malformed batch envelopes.
    if isinstance(answer, dict) and set(answer) == {'items'} and isinstance(answer['items'], list):
        items = answer['items']
        if len(items) < len(docs) and all(isinstance(r, dict) and type(r.get('index')) is int for r in items):
            missing = sorted(set(range(len(docs))) - {r['index'] for r in items})
            answer = {'items': items + [{'index': i, 'claims': None} for i in missing]}
    return parse_items(answer, docs, web=True)


def dispatch(router, provider, batch, answers, db=None, attempt_ids=None):
    from .source_metrics import inputs
    batch = {key: doc for key, doc in batch.items()
             if not (db is not None and revocations.blocked(db, doc.get('_binding', {})))
             and not is_collect_denied(key[0]) and not (doc.get('_source') and is_collect_denied(doc['_source']))}
    if not batch:
        return None
    docs = list(batch.values())
    try:
        with inputs('reconfirm', [(key[0], doc.get('_binding', {}).get('final_url'))
                                  for key, doc in batch.items()]):
            parsed = router.ask(payload_items(docs), policy=Policy.EXTRACTION, reconfirm_provider=provider,
                                validate=lambda answer: parse_batch(answer, docs))
    except CollectError as error:
        if error.reason != 'model_invalid':
            quota = error.reason in ('model_rate_limited', 'model_insufficient_balance')
            for key in batch:
                answers[key] = ([], [], error.reason)
            return 'quota' if quota else 'model_unavailable'
        parsed = error.partial if isinstance(error, ModelInvalid) else None
        parsed = parsed or [None] * len(docs)
    attempt_id = getattr(router, 'last_attempt_id', None)
    if attempt_ids is not None and attempt_id is not None:
        for key in batch:
            attempt_ids[key] = attempt_id
    for key, result in zip(batch, parsed):
        answers[key] = (*result, None) if result is not None else ([], [], 'model_invalid')
    return None


def outcome(claim, answer):
    claims, dropped, error = answer
    if error:
        return 'parse_error'
    same_field = [item for item in claims if item['field'] == claim['field']]
    for item in same_field:
        identity = deterministic_id('collector-claim', claim['receipt_id'], item['field'], item['value'])
        if identity == claim['claim_id'] and item['value'] == json.loads(claim['value_json']):
            return None
    if same_field:
        return 'value_mismatch'
    return 'grounding_rejected' if dropped else 'not_found'


def retry(db, claim, reason, now):
    delays = {'source_unavailable': 24, 'not_found': 48, 'value_mismatch': 168}
    if reason in delays:
        return now + timedelta(hours=delays[reason])
    if reason in ('parse_error', 'grounding_rejected'):
        policy = runtime.BACKOFF['model_invalid' if reason == 'parse_error' else 'model_grounding_rejected']
        failures = db.execute("""SELECT count(*) FROM reconfirm_attempts WHERE claim_id=?
            AND reason IN ('parse_error','grounding_rejected')""", (claim['claim_id'],)).fetchone()[0]
        if failures < len(policy):
            return now + timedelta(hours=policy[failures])
    elif reason != 'source_changed':
        return None
    # Quarantine this immutable evidence version. New receipts have new claim IDs.
    return now.replace(year=9999, month=12, day=31)


def run(db, ledger, grants, targets, jobs, waiting, directory, clock, router, fetch, answers, gaps,
        *, approved=(), before_bulk=None):
    size = reconfirm_limits()
    run_id, provider = uuid4().hex, model_only()
    summary = Counter()
    store.expire_reconfirm(db, kst_now(clock))

    def finish(stop):
        # Keep the existing retryable model_unavailable claim outcome in the ledger.
        if stop == 'model_unavailable' and (router.dispatch_stop() == 'model_budget_exhausted'
                                            or router.deadline_exhausted):
            stop = 'model_budget_exhausted'
        summary['reserved'] = db.execute(
            "SELECT count(*) FROM reconfirm_attempts WHERE outcome='reserved'").fetchone()[0]
        return {**summary, **store.reconfirm_counts(db, run_id=run_id), 'stop': stop, 'run_id': run_id}

    if not size:
        if before_bulk:
            before_bulk()
        return finish('disabled')
    if not provider:
        if before_bulk:
            before_bulk()
        return finish('single_provider_required')
    try:
        priority = published(directory)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        priority = set()
    if not priority:
        summary['mapping_unavailable'] = True
    selected = candidates(db, ledger, grants, targets, jobs, waiting, clock, priority, gaps,
                          approved=approved)
    summary['selected'] = len(selected)
    summary['never_attempted'] = sum(not c['started_at'] for c in selected)
    summary['_selected_ids'] = tuple(c['claim_id'] for c in selected)
    first = sum((c['requested_url'], c['venue_id'], c['venue_key']) in approved for c in selected)
    queue = iter(selected[:first])
    evidence = {}
    attempt_ids = {}
    bulk = False
    while True:
        if router.dispatch_stop():
            return finish('quota' if provider in router.quota else 'model_unavailable')
        reserved = store.reserve_reconfirm(db, queue, run_id, kst_now(clock), size)
        if not reserved:
            if bulk:
                return finish('empty')
            bulk = True
            if before_bulk:
                before_bulk()
                if provider in router.quota:
                    return finish('quota')
            queue = iter(selected[first:])
            continue
        batch, pending = {}, []
        stop = None
        for attempt, claim in reserved:
            if stop:
                pending.append((attempt, claim, None, None))
                continue
            if revocations.blocked(db, claim, grants.scope):
                pending.append((attempt, claim, None, 'source_unavailable'))
                continue
            rid = claim['receipt_id'], claim['rules_input_hash']
            if rid not in evidence:
                page = fetch(claim['requested_url'], claim['job'])
                if page:
                    stop = page.get('stop')
                    if stop == 'model_unavailable':
                        pending.append((attempt, claim, None, None))
                        continue
                evidence[rid] = recover(claim, page, summary)
            documents, reason = evidence[rid]
            doc = locate(claim, documents)
            key = None
            if not doc:
                reason = reason or 'source_unavailable'
            else:
                key = (claim['requested_url'], claim['content_hash'], doc['offset'])
                if key not in answers and key not in batch and not stop:
                    if batch and not batches_fit(payload_items([*batch.values(), doc])):
                        stop = dispatch(router, provider, batch, answers, db, attempt_ids)
                        batch.clear()
                    if not stop:
                        batch[key] = dict(doc, _binding=claim)
            pending.append((attempt, claim, key, reason))
        if batch and not stop:
            stop = dispatch(router, provider, batch, answers, db, attempt_ids)
        for attempt, claim, key, reason in pending:
            if revocations.blocked(db, claim, grants.scope):
                with db:
                    revocations.revoke_receipt(db, claim['receipt_id'], 'source_revoked', scope=grants.scope)
                continue
            answer = answers.get(key)
            if answer and answer[2] in (None, 'model_invalid'):
                reason = outcome(claim, answer)
            elif stop in ('quota', 'model_unavailable'):
                reason = reason or stop
            else:
                reason = reason or 'source_unavailable'
            now = kst_now(clock)
            success_key = store.success_key_for(claim) if reason is None else None
            store.finish_reconfirm(db, attempt, claim, reason, now, retry(db, claim, reason, now),
                                   model_attempt_id=attempt_ids.get(key), success_key=success_key)
        if stop:
            return finish(stop)
