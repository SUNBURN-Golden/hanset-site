"""Counts-only policy, promotion, and reconciliation diagnostics. No writes."""
from collections import Counter, defaultdict
from contextlib import closing
from itertools import combinations
from pathlib import Path
import sqlite3
from time import monotonic

from hanset_active.util.timeutil import Clock, kst_now

from . import CollectError
from .diagnostic_db import ledger
from .ground import FIELDS, offline_diagnostics
from .independence import Independence
from .normalize import stable_json
from .official_review import OfficialReview, direct_evidence, public_evidence
from .plan import identity
from .promotion import assess
from .promotion_ops import automatic_policy, current_inventory, snapshot_assessment_inputs
from .promotion_policy import PolicyInvalid, approval_for, load_policy
from .store import read_claims, stored_candidates

_COUNTS = ('claims_assessed', 'claims_eligible', 'eligible_value_groups',
           'multiple_evidence_groups', 'pairs_assessed', 'independent_pairs',
           'pairs_rejected', 'conflict_groups', 'fact_candidates', 'internal_facts', 'current_official')


def add_policy_commands(modes):
    for name in ('audit', 'diagnose'):
        command = modes.add_parser(name)
        command.add_argument('--dry-run', action='store_true', required=True)
        command.add_argument('--policy', type=Path)


def run_policy_command(settings, args):
    return diagnose(settings, policy_path=args.policy, audit_only=args.policy_command == 'audit')


def _assessment_inputs(settings, inventory, clock, testing):
    """Reconcile grants only on a private copy, never on the URI connection."""
    with closing(sqlite3.connect(':memory:')) as snapshot:
        snapshot.row_factory = sqlite3.Row
        with ledger(settings.data_dir / 'collector.sqlite3') as db:
            if db is None:
                return [], []
            deadline = monotonic() + 30

            def check_timeout(*_):
                if monotonic() > deadline:
                    raise sqlite3.OperationalError('snapshot_timeout')

            db.backup(snapshot, pages=256, progress=check_timeout)
        snapshot_assessment_inputs(snapshot, inventory, clock=clock, testing=testing)
        return read_claims(snapshot), stored_candidates(snapshot)


def audit_approvals(approvals, review):
    urls = Counter(row['source_url'] for row in approvals)
    origins = defaultdict(set)
    for row in approvals:
        origins[identity(row), row['registrable_domain']].add(row['document_origin_group'])
    blocked = Counter()
    current = set()
    for row in approvals:
        url = row['source_url']
        if urls[url] > 1:
            blocked['duplicate_source_url'] += 1
        elif len(origins[identity(row), row['registrable_domain']]) > 1:
            blocked['ambiguous_document_origin'] += 1
        elif row['source_kind'] != 'web' or row.get('review_only'):
            blocked['not_official_web'] += 1
        elif identity(row) not in review.targets:
            blocked['target_removed'] += 1
        elif not review.matches(row):
            blocked['ownership_or_binding_unverified'] += 1
        else:
            current.add(url)
    return {'approvals': len(approvals), 'current_official_urls': len(current),
            'blocked': sum(blocked.values()), 'blocked_reasons': blocked,
            'duplicate_urls': sum(n > 1 for n in urls.values())}, current


def _field(row):
    return row['field'] if row['field'] in FIELDS else 'other'


def _vetoes(left, right):
    """Explain rejected pairs only. The assessor is authoritative for passage."""
    a, b = left['source_relationships'], right['source_relationships']
    if left['source_kind'] == right['source_kind'] == 'instagram':
        yield 'no_web_source'
    if set(a['urls']).intersection(b['urls']):
        yield 'shared_endpoint'
    if a['owners'] & b['owners']:
        yield 'shared_owner'
    if a['origins'] & b['origins']:
        yield 'shared_document_origin'
    if any(x == y or x.endswith('.' + y) or y.endswith('.' + x)
           for x in a['domains'] for y in b['domains']):
        yield 'overlapping_domain'
    if left.get('content_hash') and left['content_hash'] == right.get('content_hash'):
        yield 'same_content_hash'


def _backlog(claim, review):
    if claim['receipt_disposition'] in ('applied', 'empty_extraction'):
        return 'completed_mismatch'
    if claim.get('binding_current') == 0:
        return 'binding_revoked'
    target = review.targets.get(identity(claim))
    if (claim['receipt_disposition'] == 'rules_only' and claim.get('binding_current') == 1
            and claim['eligibility_reasons'] == ['model_confirmation_required']
            and claim['freshness'] == 'fresh' and claim.get('source_kind') == 'web'
            and target and claim.get('source_authorization')
            and claim.get('requested_url') == claim.get('final_url')
            and review.reason(target, claim['source_url'])):
        return 'awaiting_model'
    return 'review_required'


def _summary(report, policy, review, approved_urls, now, testing):
    fields = defaultdict(lambda: Counter(dict.fromkeys(_COUNTS, 0)))
    exclusions, vetoes = defaultdict(Counter), defaultdict(Counter)
    groups = defaultdict(list)
    relationships = Independence(policy, targets=review.targets.values(),
                                 venues=review.venues.values(), testing=testing)
    backlog, receipts, strict = Counter(), Counter(), Counter()
    by_id = {row['claim_id']: row for row in report['claims']}
    for row in report['claims']:
        field = _field(row)
        metrics = fields[field]
        metrics['claims_assessed'] += 1
        exclusions[field].update(row['eligibility_reasons'])
        if row['extraction_method'] == 'rules' and not row['model_confirmed']:
            backlog[_backlog(row, review)] += 1
            state = row['receipt_disposition']
            receipts[state if state in ('applied', 'empty_extraction', 'rules_only') else 'other'] += 1
        if not row['promotion_eligible']:
            continue
        metrics['claims_eligible'] += 1
        norm = row['normalization']
        key = identity(row), field, stable_json(norm['qualifiers']), norm['comparison_key']
        groups[key].append(row)

    accepted = set()
    for candidate in report['fact_candidates']:
        metrics = fields[_field(candidate)]
        metrics['fact_candidates'] += 1
        accepted.update(tuple(sorted(pair['claim_ids'])) for pair in candidate['independence_rationale'])
        # Keep legacy internal corroboration separate from the stricter
        # official-web preview. Neither count grants publication rights.
        basis = candidate['qualification_basis']
        if basis:
            metrics['internal_facts'] += 1
        if candidate.get('conflict_id'):
            strict['conflict'] += 1
        elif basis == 'official':
            if any(by_id[cid]['requested_url'] in approved_urls and direct_evidence(by_id[cid], now)
                   for cid in candidate['current_supporting_claim_ids']):
                strict['current_official'] += 1
                metrics['current_official'] += 1
            else:
                strict['official_evidence_requires_review'] += 1
        elif basis == 'independent_agreement':
            strict['independent_only'] += 1
        else:
            strict['evidence_hold' if candidate['review_state'] == 'evidence_hold'
                   else 'needs_confirmation'] += 1

    for row in report['conflicts']:
        fields[_field(row)]['conflict_groups'] += 1
    for (_, field, _, _), rows in groups.items():
        metrics = fields[field]
        metrics['eligible_value_groups'] += 1
        if len(rows) < 2:
            continue
        metrics['multiple_evidence_groups'] += 1
        for row in rows:
            approved, _ = approval_for(row, policy)
            row['source_relationships'], _ = relationships.describe(row, approved)
        for a, b in combinations(rows, 2):
            metrics['pairs_assessed'] += 1
            if tuple(sorted((a['claim_id'], b['claim_id']))) in accepted:
                metrics['independent_pairs'] += 1
            else:
                metrics['pairs_rejected'] += 1
                vetoes[field].update(list(_vetoes(a, b)) or ['other'])

    totals = Counter(dict.fromkeys(_COUNTS, 0))
    for counts in fields.values():
        totals.update(counts)
    return {'totals': totals, 'exclusions': report['eligibility_reason_counts'],
            'by_field': {field: {**fields[field], 'exclusions': exclusions[field],
                                 'pair_vetoes': vetoes[field]} for field in sorted(fields)},
            'official_review': strict, 'unconfirmed_rules': sum(backlog.values()),
            'rules_backlog': backlog, 'rules_receipt_status': receipts}


def _same_value(settings):
    """Count repeated same-source observations missing a confirmation link."""
    with ledger(settings.active_dir / 'active.sqlite3') as db:
        if db is None:
            raise CollectError('promotion_authorization_unavailable')
        row = db.execute('''
            SELECT COUNT(DISTINCT o.obs_id) AS observations,
                   COUNT(DISTINCT c.obs_id) AS linked
            FROM venue_fields f JOIN venues v ON v.venue_id=f.venue_id
            JOIN observations initial ON initial.obs_id=f.obs_id
            JOIN observations o ON o.venue_key=v.venue_key AND o.field=f.field
                AND o.value_hash=f.value_hash AND o.source_url=initial.source_url
            LEFT JOIN confirmations c ON c.vf_id=f.vf_id AND c.obs_id=o.obs_id
            WHERE f.valid_to IS NULL AND f.label_status='fact' AND o.label_status='fact'
                AND o.source_type='own_site' AND initial.source_type='own_site'
                AND v.state!='closed' AND julianday(o.observed_at)>julianday(f.valid_from)
                AND NOT EXISTS (SELECT 1 FROM venue_fields prior WHERE prior.obs_id=o.obs_id)
        ''').fetchone()
        return {'same_value_observations': row['observations'], 'linked': row['linked'],
                'unlinked': row['observations'] - row['linked']}


@offline_diagnostics()
def diagnose(settings, *, policy_path=None, audit_only=False, clock=None, testing=False):
    clock = clock or Clock()
    now = kst_now(clock)
    base = {'dry_run': True, 'auto_publish_to_site': False}
    try:
        if policy_path is None:
            policy, warning = automatic_policy(settings, today=now.date())
            base.update(warning)
        else:
            policy = load_policy(policy_path, today=now.date())
        if audit_only and 'warning' in base:
            return {**base, 'state': 'error', 'reason': base['warning']}
        inventory = current_inventory(settings, now=now, testing=testing, bounded=True)
        if audit_only:
            claims = public_evidence(settings, inventory['authorization'])
        else:
            claims, stored = _assessment_inputs(settings, inventory, clock, testing)
        review = OfficialReview(inventory, claims=claims, now=now)
        audit, approved = audit_approvals(policy['approvals'], review)
        result = {**base, 'state': 'ok', 'reason': 'ok', 'policy': audit}
        if audit_only:
            if audit['blocked']:
                result.update(state='error', reason='policy_review_required')
            return result
        report = assess(claims, stored, policy, now=now, authorization=inventory['authorization'],
                        venues=inventory['recorded_venues'], testing=testing)
        return {**result, **_summary(report, policy, review, approved, now, testing),
                'confirmations': _same_value(settings)}
    except PolicyInvalid as error:
        return {**base, 'state': 'error', 'reason': error.reason, 'detail': error.detail}
    except CollectError as error:
        return {**base, 'state': 'error', 'reason': error.reason}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return {**base, 'state': 'error', 'reason': 'state_corrupt'}
