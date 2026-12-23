"""Scheduled, claim-budgeted verification against freshly guarded web evidence."""
from collections import Counter, defaultdict
from datetime import timedelta
import json
from uuid import uuid4

from hanset_active.config import REPO_ROOT
from hanset_active.crawl_policy import is_naver
from hanset_active.db import deterministic_id
from hanset_active.util.timeutil import kst_now
from hanset_active.util.urls import is_excluded, registrable_domain

from . import CollectError, ModelInvalid, published_priority, runtime, store
from .change_feeds import _mapping
from .config import domain_allowed, reconfirm_limits
from .deepseek import Policy, model_only
from .ground import normalize, parse_items, payload_items
from .normalize import stable_json
from .promotion import _identity, revalidate_bindings
from .targets import canonical_requested_url, fetch_url_allowed
from .web_extraction import batches_fit, fragments, page_text

PRIORITY = {'price_day_pass', 'hours', 'closures', 'tattoo_policy', 'foreigner_policy', 'drop_in_available'}
STOPS = {'disabled', 'single_provider_required', 'empty', 'run_cap', 'daily_budget', 'quota',
         'model_unavailable', 'active_body_cap', 'proxy_unavailable'}
VENUES = REPO_ROOT / 'site/content/venues.json'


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
    return is_naver(url) or registrable_domain(url) in ('instagram.com', 'instagr.am')


def candidates(db, ledger, grants, targets, jobs, waiting, clock, priority, gaps):
    roots = defaultdict(list)
    for job in jobs:
        if job['dispatchable'] and not excluded(job['url']):
            roots[job['requested_url'], job['venue_id'], job['venue_key']].append(job)
    selected = []
    rows = [dict(row) for row in store.reconfirm_candidates(db, grants.scope, kst_now(clock))
            if row['requested_url'] and row['source_url'] and row['final_url']]
    for row in rows:
        row['source_authorization'] = json.loads(row['authorization_json']) if row['authorization_json'] else None
    revalidate_bindings(rows, targets, testing=grants.testing)
    ambiguous = {(target['venue_id'], target['venue_key']) for target in targets
                 if target.get('manual_identity_ambiguous')}
    for row in rows:
        url, parent = row['requested_url'], row['parent_url']
        venue = row['venue_id'], row['venue_key']
        if (not _identity(row) or venue in ambiguous or row.get('binding_current') == 0
                or (url, *venue) in waiting
                or excluded(url) or excluded(row['final_url']) or runtime.retry_hold(ledger, row, clock)):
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
            rank = (published_priority.tier(row, gaps), venue not in priority,
                    row['field'] not in PRIORITY, row['started_at'] or '', row['claim_id'])
            selected.append((rank, {**row, 'job': job}))
            break
    return (claim for _, claim in sorted(selected, key=lambda item: item[0]))


def recover(claim, page):
    if not page or page['disposition'] != 'ready':
        return [], 'source_unavailable'
    auth = claim['source_authorization']
    if page['final_url'] != claim['final_url'] or auth != page['source_authorization']:
        return [], 'source_changed'
    layout = page_text(page['text'])
    if store.digest(layout.replace('\n', ' ')) != claim['content_hash']:
        return [], 'source_changed'
    try:
        documents = list(fragments(layout))
    except CollectError:
        return [], 'source_unavailable'
    if claim['rules_input_hash'] and store.digest(stable_json(documents)) != claim['rules_input_hash']:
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


def dispatch(router, provider, batch, answers):
    docs = list(batch.values())
    try:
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


def run(db, ledger, grants, targets, jobs, waiting, directory, clock, router, fetch, answers, gaps):
    cap, daily, size = reconfirm_limits()
    run_id, provider = uuid4().hex, model_only()
    summary = {}

    def finish(stop):
        return {**summary, **store.reconfirm_counts(db, run_id=run_id), 'stop': stop}

    if not cap or not daily or not size:
        return finish('disabled')
    if not provider:
        return finish('single_provider_required')
    try:
        priority = published(directory)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        priority = set()
    if not priority:
        summary['mapping_unavailable'] = True
    queue = candidates(db, ledger, grants, targets, jobs, waiting, clock, priority, gaps)
    evidence = {}
    while cap:
        reserved = store.reserve_reconfirm(db, queue, run_id, kst_now(clock), min(size, cap), daily)
        if not reserved:
            return finish('daily_budget' if reserved is None else 'empty')
        cap -= len(reserved)
        batch, pending = {}, []
        stop = None
        for attempt, claim in reserved:
            if stop:
                pending.append((attempt, claim, None, None))
                continue
            rid = claim['receipt_id'], claim['rules_input_hash']
            if rid not in evidence:
                page = fetch(claim['requested_url'], claim['job'])
                if page:
                    stop = page.get('stop')
                evidence[rid] = recover(claim, page)
            documents, reason = evidence[rid]
            doc = locate(claim, documents)
            key = None
            if not doc:
                reason = reason or 'source_unavailable'
            else:
                key = (claim['requested_url'], claim['content_hash'], doc['offset'])
                if key not in answers and key not in batch and not stop:
                    if batch and not batches_fit(payload_items([*batch.values(), doc])):
                        stop = dispatch(router, provider, batch, answers)
                        batch.clear()
                    if not stop:
                        batch[key] = doc
            pending.append((attempt, claim, key, reason))
        if batch and not stop:
            stop = dispatch(router, provider, batch, answers)
        for attempt, claim, key, reason in pending:
            answer = answers.get(key)
            if answer and answer[2] in (None, 'model_invalid'):
                reason = outcome(claim, answer)
            elif stop in ('quota', 'model_unavailable'):
                reason = reason or stop
            else:
                reason = reason or 'source_unavailable'
            now = kst_now(clock)
            store.finish_reconfirm(db, attempt, claim, reason, now, retry(db, claim, reason, now))
        if stop:
            return finish(stop)
    return finish('run_cap')
