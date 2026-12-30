"""Counts-only policy, promotion, and reconciliation diagnostics. No writes."""
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
import sqlite3
from time import monotonic, sleep

from hanset_active.util.timeutil import Clock, kst_now

from . import CollectError, reconfirm
from .diagnostic_db import LedgerConnection, ledger
from .ground import offline_diagnostics
from .official_review import OfficialReview, audit_approvals, direct_evidence, evidence_gaps, public_evidence
from .plan import identity
from .promotion import assess, diagnostic_field, revalidate_bindings
from .promotion_ops import automatic_policy, current_inventory, snapshot_assessment_inputs
from .promotion_policy import PolicyInvalid, load_policy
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


def _retry_snapshot(settings, snapshot):
    """Copy only retry metadata. A concurrent usage exporter may open/close WAL."""
    from .runtime import _RETRY_COLUMNS

    names = ['requested_url', 'venue_id', 'venue_key', 'content_hash', 'reason', 'retry_at', 'fetch_url']
    for attempt in range(3):
        try:
            with ledger(settings.active_dir / 'collect-runtime.sqlite3') as db:
                if db is None:
                    return
                columns = {row[1] for row in db.execute('PRAGMA table_info(extraction_retries)')}
                if not columns:
                    return
                fields = names + [key for key in ('parent_url', *_RETRY_COLUMNS) if key in columns]
                where = " WHERE scope='default'" if 'scope' in columns else ''
                rows = list(db.execute('SELECT ' + ','.join(fields) + ' FROM extraction_retries' + where))
            break
        except sqlite3.OperationalError as exc:
            if attempt == 2 or str(exc) not in ('database_changed', 'database_transition'):
                raise
            sleep(0.02)
    snapshot.executemany('INSERT INTO extraction_retries (' + ','.join(fields) + ') VALUES ('
                         + ','.join('?' for _ in fields) + ')', rows)


def _assessment_inputs(settings, inventory, clock, testing, policy, now):
    """Reconcile grants only on a private copy, never on the URI connection."""
    with closing(sqlite3.connect(':memory:', factory=LedgerConnection)) as snapshot:
        snapshot.audit_dir = settings.active_dir
        snapshot.row_factory = sqlite3.Row
        snapshot.execute("PRAGMA temp_store=MEMORY")
        with ledger(settings.data_dir / 'collector.sqlite3') as db:
            if db is None:
                _, _, evidence = evidence_gaps(None, inventory, [], policy, now)
                return [], [], {'rules_backlog': {}, 'rules_latest_attempt': {}, 'approved_evidence': evidence}
            deadline = monotonic() + 30

            def check_timeout(*_):
                if monotonic() > deadline:
                    raise sqlite3.OperationalError('snapshot_timeout')

            db.backup(snapshot, pages=256, progress=check_timeout)
        work = {}
        with closing(sqlite3.connect(':memory:')) as retries:
            from .runtime import _RETRY_COLUMNS, _SCHEMA
            retries.executescript(_SCHEMA)
            for field, definition in _RETRY_COLUMNS.items():
                retries.execute(f'ALTER TABLE extraction_retries ADD COLUMN {field} {definition}')
            _retry_snapshot(settings, retries)
            _, reviews = reconfirm.holds(retries, now)
            snapshot_assessment_inputs(snapshot, inventory, clock=clock, testing=testing, work=work, reviews=reviews)
            claims = read_claims(snapshot)
            revalidate_bindings(claims, inventory['authorization'], testing=testing)
            queues = reconfirm.classify(snapshot, retries, work, inventory['authorization'], clock,
                                       inventory['published_gaps'], claims)
        _, _, evidence = evidence_gaps(snapshot, inventory, claims, policy, now)
        return claims, stored_candidates(snapshot), {**queues, 'approved_evidence': evidence}


def _legacy_backlog(claim, review):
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


def _summary(report, review, approved_urls, now):
    fields = defaultdict(lambda: Counter(dict.fromkeys(_COUNTS, 0)))
    for field, counts in report['by_field'].items():
        if not counts['claims_assessed']:
            continue
        metrics = fields[field]
        for key in ('claims_assessed', 'claims_eligible', 'pairs_assessed', 'independent_pairs',
                    'pairs_rejected', 'conflict_groups'):
            metrics[key] = counts[key]
        volume = counts['value_group_reasons']
        metrics['eligible_value_groups'] = counts['value_groups_assessed'] - volume.get('no_eligible_claims', 0)
        metrics['multiple_evidence_groups'] = counts['value_groups_assessed'] - sum(volume.values())
    backlog, receipts, strict = Counter(), Counter(), Counter()
    by_id = {row['claim_id']: row for row in report['claims']}
    for row in report['claims']:
        if row['extraction_method'] == 'rules' and not row['model_confirmed']:
            backlog[_legacy_backlog(row, review)] += 1
            state = row['receipt_disposition']
            receipts[state if state in ('applied', 'empty_extraction', 'rules_only') else 'other'] += 1

    for candidate in report['fact_candidates']:
        metrics = fields[diagnostic_field(candidate['field'])]
        metrics['fact_candidates'] += 1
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

    totals = Counter(dict.fromkeys(_COUNTS, 0))
    for counts in fields.values():
        totals.update(counts)
    return {'totals': totals, 'exclusions': report['eligibility_reason_counts'],
            'by_field': {field: {**fields[field], 'exclusions': report['by_field'][field]['claim_exclusions'],
                                 'pair_vetoes': report['by_field'][field]['pair_vetoes']} for field in sorted(fields)},
            'official_review': strict, 'unconfirmed_rules': sum(backlog.values()),
            'rules_backlog_legacy': backlog, 'rules_receipt_status': receipts}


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
        inventory = current_inventory(settings, now=now, testing=testing, bounded=True, resolved=policy)
        if audit_only:
            claims = public_evidence(settings, inventory['authorization'])
        else:
            claims, stored, queues = _assessment_inputs(settings, inventory, clock, testing, policy, now)
        review = OfficialReview(inventory, claims=claims, now=now)
        audit, approved = audit_approvals(policy['approvals'], review)
        result = {**base, 'state': 'ok', 'reason': 'ok', 'policy': audit}
        if audit_only:
            if audit['blocked']:
                result.update(state='error', reason='policy_review_required')
            return result
        report = assess(claims, stored, policy, now=now, authorization=inventory['authorization'],
                        venues=inventory['recorded_venues'], testing=testing, include_diagnostics=True)
        return {**result, **queues, **_summary(report, review, approved, now),
                'confirmations': _same_value(settings)}
    except PolicyInvalid as error:
        return {**base, 'state': 'error', 'reason': error.reason, 'detail': error.detail}
    except CollectError as error:
        return {**base, 'state': 'error', 'reason': error.reason}
    except sqlite3.OperationalError:
        return {**base, 'state': 'error', 'reason': 'snapshot_unavailable'}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return {**base, 'state': 'error', 'reason': 'state_corrupt'}
