"""Read-only model and retry reconciliation. No raw targets, responses or IDs."""
from collections import Counter
from datetime import date

from hanset_active.util.timeutil import kst_now
from hanset_active.util.urls import registrable_domain
from . import CollectError, ModelInvalid, runtime
from .config import domain_allowed
from .diagnostic_db import ledger
from .plan import digest, identity
from .promotion_ops import current_inventory
from .targets import canonical_requested_url, eligible_jobs, fetch_url_allowed, resolve_jobs

_REASONS = {
    'model_invalid', 'model_grounding_rejected', 'source_binding_changed',
    'model_insufficient_balance', 'transport_retry', 'model_timeout', 'model_input_limit',
    'pending_extraction', 'pending_fetch', 'model_rate_limited', 'model_transport',
    'model_auth', 'model_unavailable', 'missing_credentials', 'model_interrupted', 'model_budget_exhausted',
}


def _columns(db, table):
    return {r[1] for r in db.execute(f'PRAGMA table_info({table})')}


def _claim_counts(settings, day):
    with ledger(settings.data_dir / 'collector.sqlite3') as db:
        if db is None or 'extraction_method' not in _columns(db, 'claims'):
            return None
        # Count new model extractions by observation day. Re-confirmations of
        # existing rules evidence are not new claims.
        return db.execute("""SELECT count(*) FROM claims WHERE extraction_method='model'
            AND status='source_claim' AND (? IS NULL OR substr(seen_at,1,10)=?)""", (day, day)).fetchone()[0]


def usage(settings, day=None):
    if day is not None:
        day = date.fromisoformat(day).isoformat()
    totals, reasons, channels, providers, outcomes, splits = (Counter() for _ in range(6))
    cost = Counter()
    with ledger(settings.active_dir / 'collect-runtime.sqlite3') as db:
        if db is None:
            raise CollectError('runtime_missing')
        columns = _columns(db, 'model_usage')
        # Pre-migration records remain visible as unknown. Never infer splits
        # from max_output_tokens, or subreasons from response length.
        extra = ','.join(name if name in columns else f'NULL AS {name}' for name in (
            'channel', 'split_child', 'invalid_reason', 'isolated_items', 'fence_recovered'))
        for row in db.execute(f"""SELECT provider,kind,outcome,prompt_tokens,completion_tokens,
                cost_amount,cost_currency,{extra} FROM model_usage
                WHERE (? IS NULL OR substr(dispatched_at,1,10)=?)""", (day, day)):
            if row['kind'] == 'probe':
                totals['probes'] += 1
                continue
            totals['completions'] += 1
            provider = row['provider']
            providers[provider if provider in runtime.PROVIDERS else 'unknown'] += 1
            channel = row['channel']
            channels[channel if channel in ('ranking', 'extraction') else 'unknown'] += 1
            outcome = row['outcome']
            if outcome not in _REASONS | {'ok', 'dispatched'}:
                outcome = 'other'
            outcomes[outcome] += 1
            if outcome == 'model_invalid':
                detail = row['invalid_reason']
                reasons[detail if detail in ModelInvalid.REASONS else 'unknown'] += 1
                totals['invalid_output_tokens'] += runtime.token_count(row['completion_tokens']) or 0
            if row['split_child']:
                splits[outcome] += 1
            totals['isolated_items'] += runtime.token_count(row['isolated_items']) or 0
            totals['fence_recovered'] += int(row['fence_recovered'] == 1)
            for key in ('prompt_tokens', 'completion_tokens'):
                count = runtime.token_count(row[key])
                totals[key] += count or 0
                totals['missing_' + key] += int(count is None)
            amount, currency = runtime.provider_cost(row['cost_amount'], row['cost_currency'])
            if amount is not None:
                cost[currency] += amount
            else:
                totals['unknown_cost_calls'] += 1
    claims = _claim_counts(settings, day)
    covered = not (totals['missing_prompt_tokens'] or totals['missing_completion_tokens'])
    tokens = totals['prompt_tokens'] + totals['completion_tokens']
    ratio = round(tokens / claims, 2) if claims and totals['completions'] else None
    return {'state': 'ok', 'day_kst': day, 'totals': totals, 'providers': providers,
            'channels': channels, 'outcomes': outcomes, 'split_outcomes': splits,
            'invalid_reasons': reasons, 'provider_reported_cost': cost,
            'new_model_claims': claims, 'reported_tokens_per_new_model_claim': ratio,
            'tokens_per_new_model_claim': ratio if covered else None}


def _jobs(settings, now):
    inventory = current_inventory(settings, now=now, bounded=True)
    jobs, _ = resolve_jobs(inventory['authorization'], search=None, db=None, clock=None, testing=False)
    eligible, _, _ = eligible_jobs(jobs, grant_scope='default', testing=False)
    return {(j['requested_url'], j['venue_id'], j['venue_key']): j for j in eligible}


def _target_status(row, jobs, urls):
    if jobs is None:
        return 'inventory_unavailable'
    key = row['requested_url']
    parent = row['parent_url']
    if (key, row['venue_id'], row['venue_key']) in jobs:
        return 'current'
    if key in urls:
        return 'venue_mismatch'
    if not parent:
        # Search-only leads and one-off manual inputs may live outside this
        # snapshot. Absence is not evidence that deletion is safe.
        return 'not_in_inventory'
    grant = jobs.get((parent, row['venue_id'], row['venue_key']))
    try:
        if (grant and grant['source_authorization'] and registrable_domain(key) == registrable_domain(parent)
                and domain_allowed(key, grant['domains'])
                and fetch_url_allowed(row['fetch_url'], scope_domains={registrable_domain(key)}, testing=False)
                and canonical_requested_url(row['fetch_url'], identity_mode=(
                    row['identity_mode'] if 'identity_mode' in row.keys() else None)) == key):
            return 'current_child'
    except (TypeError, ValueError):
        pass
    return 'child_without_grant'


def retries(settings, clock=None, *, review_ids=False):
    now = kst_now(clock)
    try:
        jobs = _jobs(settings, now)
    except CollectError:
        jobs = None
    urls = {key[0] for key in jobs or ()}
    targets, reasons, actions, review = (Counter() for _ in range(4))
    entries = []
    with ledger(settings.active_dir / 'collect-runtime.sqlite3') as db:
        if db is None:
            raise CollectError('runtime_missing')
        for row in db.execute('SELECT * FROM extraction_retries'):
            status = _target_status(row, jobs, urls)
            targets[status] += 1
            reason = row['reason'] if row['reason'] in _REASONS else 'unknown'
            reasons[reason] += 1
            if reason == runtime.BINDING_CHANGED:
                action = 'binding_review'
                review[status] += 1
            elif status == 'inventory_unavailable':
                action = 'unknown'
            elif status not in ('current', 'current_child'):
                action = 'dormant_review'
            elif ('retry_state' in row.keys() and row['retry_state'] == 'quarantined'
                  and row['extractor_version'] == runtime.extractor_version()):
                action = 'quarantined'
            elif row['retry_at'] > now.isoformat():
                action = 'cooldown'
            else:
                action = 'due_for_recheck'
            actions[action] += 1
            if review_ids and action in ('binding_review', 'dormant_review', 'quarantined'):
                entries.append({'target': digest(identity(row)),
                                'retry': digest([identity(row), row['requested_url']]),
                                'action': action, 'reason': reason, 'target_state': status})
    result = {'state': 'ok', 'inventory_available': jobs is not None, 'stored': sum(targets.values()),
              'targets': targets, 'reasons': reasons, 'actions': actions, 'binding_review': review}
    if review_ids:
        result['review'] = sorted(entries, key=lambda item: (item['action'], item['retry']))
    return result
