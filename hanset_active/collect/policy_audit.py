"""Read-only policy, promotion and reconciliation diagnostics."""
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
from time import monotonic, sleep

from hanset_active.util.timeutil import Clock, FakeClock, kst_now

from . import CollectError, changes, reconfirm, store
from .diagnostic_db import LedgerConnection, ledger
from .ground import offline_diagnostics
from .official_review import (OfficialReview, audit_approvals, direct_evidence, evidence_gaps,
                              public_evidence, _refreshed_disposition)
from .normalize import stable_json
from .plan import digest, identity
from .promotion import assess, diagnostic_field, revalidate_bindings, timestamp
from .promotion_ops import automatic_policy, current_inventory, snapshot_assessment_inputs
from .promotion_policy import PolicyInvalid, load_policy
from .store import read_claims, stored_candidates
from .targets import LINK_IDENTITY, canonical_requested_url, source_authorization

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


def _retry_snapshot(settings, snapshot, *, now=None):
    """Copy only retry metadata. A concurrent usage exporter may open/close WAL."""
    from .runtime import _RETRY_COLUMNS

    names = ['requested_url', 'venue_id', 'venue_key', 'content_hash', 'reason', 'retry_at', 'fetch_url']
    for attempt in range(3):
        try:
            with ledger(settings.active_dir / 'collect-runtime.sqlite3') as db:
                if db is None:
                    return 'missing'
                columns = {row[1] for row in db.execute('PRAGMA table_info(extraction_retries)')}
                if not columns:
                    return 'incompatible'
                fields = names + [key for key in ('parent_url', *_RETRY_COLUMNS) if key in columns]
                where = " WHERE scope='default'" if 'scope' in columns else ''
                rows = list(db.execute('SELECT ' + ','.join(fields) + ' FROM extraction_retries' + where))
            break
        except sqlite3.OperationalError as exc:
            if attempt == 2 or str(exc) not in ('database_changed', 'database_transition'):
                raise
            sleep(0.02)
    if now is not None:
        rows = _cut_future_retries(rows, columns, now)
    snapshot.executemany('INSERT INTO extraction_retries (' + ','.join(fields) + ') VALUES ('
                         + ','.join('?' for _ in fields) + ')', rows)
    return 'ok' if set(_RETRY_COLUMNS) <= columns else 'incompatible'


def _cut_future_retries(rows, columns, now):
    """Drop a retry only for a *future* recorded failure, never for a missing column."""
    failed = [name for name in ('first_failed_at', 'last_failed_at') if name in columns]
    if not failed:
        return rows  # Column-absence edge: keep all rows, do not "drop" on a missing column.
    kept = []
    for row in rows:
        if any((at := timestamp(row[name])) is not None and at > now for name in failed):
            continue
        kept.append(row)
    return kept


@contextmanager
def collector_snapshot(settings):
    """Close and validate the bounded source read before using the private copy."""
    with closing(sqlite3.connect(':memory:', factory=LedgerConnection)) as snapshot:
        snapshot.audit_dir = settings.active_dir
        snapshot.row_factory = sqlite3.Row
        snapshot.execute("PRAGMA temp_store=MEMORY")
        with ledger(settings.data_dir / 'collector.sqlite3') as db:
            if db is not None:
                deadline = monotonic() + 30

                def check_timeout(*_):
                    if monotonic() > deadline:
                        raise sqlite3.OperationalError('snapshot_timeout')

                db.backup(snapshot, pages=256, progress=check_timeout)
        yield snapshot if db is not None else None


def database_error(exc):
    if isinstance(exc, sqlite3.OperationalError) and not str(exc).startswith(('no such', 'has no column')):
        return 'snapshot_unavailable'
    return 'incompatible'


@contextmanager
def retry_snapshot(settings, *, inputs=None, now=None):
    from .runtime import _RETRY_COLUMNS, _SCHEMA
    with closing(sqlite3.connect(':memory:')) as retries:
        retries.executescript(_SCHEMA)
        for field, definition in _RETRY_COLUMNS.items():
            retries.execute(f'ALTER TABLE extraction_retries ADD COLUMN {field} {definition}')
        try:
            status = _retry_snapshot(settings, retries, now=now)
        except (sqlite3.Error, OSError, ValueError) as exc:
            if inputs is None:
                raise
            retries.rollback()
            status = database_error(exc)
        if inputs is not None:
            if status == 'ok' and any(
                    timestamp(at) is None or state not in ('pending', 'cooldown', 'review', 'quarantined')
                    for at, state in retries.execute('SELECT retry_at,retry_state FROM extraction_retries')):
                status = 'invalid'
            inputs['runtime'] = status
        yield retries


_BACKLOG = {'reserved', 'awaiting_model', 'retry_pending', 'source_changed', 'value_mismatch',
            'grounding_quarantined', 'binding_restore_pending', 'binding_revoked', 'review_required'}
_ATTEMPTS = {'quota', 'mismatch', 'never_attempted', 'reserved', 'interrupted', 'failed', 'confirmed', 'source_changed',
             'source_unavailable', 'value_mismatch', 'not_found', 'parse_error', 'grounding_rejected',
             'model_unavailable', 'model_budget_exhausted', 'proxy_unavailable'}

_BACKLOG_BUCKETS = {
    'reserved': 'model', 'awaiting_model': 'model', 'retry_pending': 'model',
    'source_changed': 'source', 'value_mismatch': 'model', 'grounding_quarantined': 'model',
    'binding_restore_pending': 'authorization', 'binding_revoked': 'authorization',
    'review_required': 'source',
}


def _backlog_attribution(backlog):
    """Classify the rules backlog into 승인/모델/원문/발행 buckets.

    Kept separate from the run-scoped store.cohort_attribution and never summed
    with rules_backlog or rules_backlog_legacy.
    """
    if not isinstance(backlog, dict):
        return None
    buckets = dict.fromkeys(('authorization', 'model', 'source', 'publication', 'unknown'), 0)
    for state, count in backlog.items():
        buckets[_BACKLOG_BUCKETS.get(state, 'unknown')] += count
    return buckets


def _single(counts, allowed):
    if sum(counts.values()) == 1:
        return next((name for name, n in counts.items() if n == 1 and name in allowed), 'unknown')
    return 'unknown'


def _invalid_attempts(db, now):
    """Use the same latest row as classify. A lease or retry may extend past now."""
    invalid = set()
    for row in db.execute("""SELECT a.*,c.seen_at,c.receipt_id AS claim_receipt FROM reconfirm_attempts a
            JOIN claims c USING(claim_id)
            WHERE a.attempt_id IN (SELECT max(attempt_id) FROM reconfirm_attempts GROUP BY claim_id)
            AND c.extraction_method='rules'"""):
        seen, start = timestamp(row['seen_at']), timestamp(row['started_at'])
        if row['receipt_id'] != row['claim_receipt'] or not seen or not start or not seen <= start <= now:
            invalid.add(row['claim_id'])
        elif row['outcome'] == 'reserved':
            lease = timestamp(row['lease_until'])
            if row['finished_at'] is not None or not lease or lease <= start:
                invalid.add(row['claim_id'])
        else:
            finish = timestamp(row['finished_at'])
            if not finish or not start <= finish <= now:
                invalid.add(row['claim_id'])
    return invalid


def _classifications(snapshot, retries, work, inventory, clock, claims, policy, detail):
    args = (snapshot, retries, work, inventory['authorization'], clock, inventory['published_gaps'])
    if detail is None:
        return reconfirm.classify(*args, claims)
    errors = (sqlite3.Error, CollectError, KeyError, ValueError, TypeError, AttributeError, TimeoutError)
    try:
        queues = reconfirm.classify(*args, claims)
    except errors:
        return {'rules_backlog': None, 'rules_latest_attempt': None}
    # classify uses the entire job set to select candidates, but counts only
    # the supplied claims. Keep selection identical even for a single claim.
    approved = {(*identity(row), row['source_url']) for row in policy['approvals']}
    deadline = monotonic() + 30
    for claim in claims:
        cid = claim['claim_id']
        if (claim['model_confirmed'] or claim['extraction_method'] != 'rules' or cid in detail
                or (*identity(claim), claim['requested_url']) not in approved):
            continue
        if monotonic() >= deadline:
            break
        try:
            row = reconfirm.classify(*args, claims=[claim])
            detail[cid] = (_single(row['rules_backlog'], _BACKLOG),
                           _single(row['rules_latest_attempt'], _ATTEMPTS))
        except errors:
            detail[cid] = ('unknown', 'unknown')
    return queues


def _in_time(claim, now):
    at = timestamp(claim.get('seen_at'))
    return at is None or at <= now


def _reconciled(snapshot, retries, inventory, clock, testing, policy, now, *, explain=None):
    work = {}
    runtime_ok = explain is None or explain.runtime_ok
    if runtime_ok:
        reviews = reconfirm.holds(retries, now)[1]
    else:
        # A missing retry ledger cannot clear a review hold. Still reconcile
        # revocations and leave grants that need no restoration usable.
        reviews = {tuple(r) for r in snapshot.execute("""
            SELECT r.requested_url,r.venue_id,r.venue_key FROM receipts r
            JOIN web_receipt_scopes s USING(receipt_id) WHERE s.scope='default' AND s.binding_current=0""")}
    snapshot_assessment_inputs(snapshot, inventory, clock=clock, testing=testing, work=work, reviews=reviews)
    claims = read_claims(snapshot)
    revalidate_bindings(claims, inventory['authorization'], testing=testing)
    # Count only claims whose latest attempt is knowable at the report clock.
    # Leave the full job set intact for reconfirm's candidate selection.
    backlog = ([c for c in claims if _in_time(c, now) and c['claim_id'] not in explain.invalid_confirmations]
               if explain is not None
               else [c for c in claims if _in_time(c, now)])
    queues = (_classifications(snapshot, retries, work, inventory, clock, backlog, policy,
                               explain.models if explain else None)
              if runtime_ok else {'rules_backlog': None, 'rules_latest_attempt': None})
    if explain is not None:
        # An out-of-time completed attempt proves neither a confirmation
        # nor a pending retry. Do not classify it as a new rules backlog item.
        explain.check_assessment(snapshot, claims, work['grants'].pending)
    _, _, evidence = evidence_gaps(snapshot, inventory, claims, policy, now,
                                   states=explain.states if explain else None)
    return claims, stored_candidates(snapshot), {**queues, 'approved_evidence': evidence}


def _assessment_inputs(settings, inventory, clock, testing, policy, now):
    """Reconcile grants only on a private copy, never on the URI connection."""
    with collector_snapshot(settings) as snapshot:
        if snapshot is None:
            _, _, evidence = evidence_gaps(None, inventory, [], policy, now)
            return [], [], {'rules_backlog': {}, 'rules_latest_attempt': {}, 'approved_evidence': evidence}
        with retry_snapshot(settings, now=now) as retries:
            return _reconciled(snapshot, retries, inventory, clock, testing, policy, now)


def official_support(candidate, by_id, approved_urls, now):
    if candidate.get('conflict_id') or candidate['qualification_basis'] != 'official':
        return set()
    return {cid for cid in candidate['current_supporting_claim_ids']
            if by_id[cid]['requested_url'] in approved_urls and direct_evidence(by_id[cid], now)}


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
            if official_support(candidate, by_id, approved_urls, now):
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
                'cohort_attribution': _backlog_attribution(queues['rules_backlog']),
                'confirmations': _same_value(settings)}
    except PolicyInvalid as error:
        return {**base, 'state': 'error', 'reason': error.reason, 'detail': error.detail}
    except CollectError as error:
        return {**base, 'state': 'error', 'reason': error.reason}
    except sqlite3.OperationalError:
        return {**base, 'state': 'error', 'reason': 'snapshot_unavailable'}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return {**base, 'state': 'error', 'reason': 'state_corrupt'}


# An empty old database is not evidence of an empty queue. Check columns
# even for SELECT * readers that would otherwise return no rows.
_REQUIRED = {
    'receipts': 'receipt_id source_kind source_url requested_url final_url venue_id venue_key content_hash '
                'created_at authorization_json hash_version disposition binding_current identity_mode',
    'claims': 'receipt_id claim_id field value_json quote source_url source_kind source_type content_hash '
              'venue_id venue_key seen_at status rights evidence_origin evidence_role verbatim_source '
              'locator_json extraction_method',
    'web_receipt_scopes': 'receipt_id scope binding_current parent_url',
    'web_target_observations': 'url_hash identity_mode content_hash disposition observed_at',
    'reconfirm_attempts': 'attempt_id claim_id receipt_id started_at finished_at outcome reason retry_at lease_until',
    'claim_reconciliations': 'reconciliation_id claim_id disposition at',
    'verified_observations': 'claim_id observed_at locator_json',
    'fact_candidates': 'candidate_id field review_state normalized_value_json qualifiers_json',
    'fact_candidate_claims': 'candidate_id claim_id',
}


def has_columns(db, table, names):
    return set(names.split()) <= {r[1] for r in db.execute(f'PRAGMA table_info({table})')}


def _recent(value, now):
    at = timestamp(value)
    if not at or at > now:
        return 'unknown'
    return 'stale' if now - at > timedelta(days=90) else 'current'


def _latest(db):
    # As in stored_coverage, pick the rowid across ALL owners and scopes
    # before testing bindings, evidence, age, or even the presence of a scope.
    refreshed = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='evidence_refresh'").fetchone())
    extra = (',f.result AS refresh_result,f.checked_at AS refresh_checked_at' if refreshed
             else ',NULL AS refresh_result,NULL AS refresh_checked_at')
    join = ' LEFT JOIN evidence_refresh f USING(receipt_id)' if refreshed else ''
    return {row['requested_url']: dict(row) for row in db.execute(
        'SELECT r.*,s.parent_url,s.binding_current AS scope_current' + extra
        + ' FROM receipts r LEFT JOIN web_receipt_scopes s ON s.receipt_id=r.receipt_id AND s.scope=\'default\''
        + join
        + ' WHERE r.rowid IN (SELECT max(rowid) FROM receipts WHERE source_kind=\'web\' GROUP BY requested_url)')}


def _bound(receipt):
    return receipt['binding_current'] == receipt['scope_current'] == 1


def _receipt_failures(receipt, key, url, auth, now, reconciled):
    reasons = set()
    if identity(receipt) != key:
        return {'identity_conflict'}
    if receipt['parent_url'] is not None or receipt['source_url'] != url or receipt['final_url'] != url:
        reasons.add('url_mismatch')
    elif auth and json.loads(receipt['authorization_json'] or 'null') != auth:
        reasons.add('authorization_changed')
    if reconciled and not (_bound(receipt) and _bound(reconciled)):
        reasons.add('binding_revoked')
    if (receipt['identity_mode'] not in (None, LINK_IDENTITY)
            or canonical_requested_url(url, identity_mode=receipt['identity_mode'], max_length=2000) != url):
        reasons.add('unknown')
    if receipt['hash_version'] != store.FULL_HASH_VERSION or not changes.HEX.fullmatch(receipt['content_hash']):
        reasons.add('without_direct_evidence')
    age = _recent(receipt['created_at'], now)
    if age != 'current':
        reasons.add(age)
    disposition = _refreshed_disposition(receipt, now)
    if disposition != receipt['disposition']:
        # A later re-extraction overrides the original disposition. Age the
        # refresh itself so a stale refresh cannot resurrect an old receipt.
        refresh_age = _recent(receipt.get('refresh_checked_at'), now)
        if refresh_age != 'current':
            reasons.add(refresh_age)
    if disposition == 'empty_extraction':
        reasons.add('empty_extraction')
    elif disposition not in ('applied', 'rules_only'):
        reasons.add('unknown')
    return reasons


class ApprovalEvidence:
    """Private indexes. Retain the saved and reconciled bindings separately."""

    def __init__(self, db, retries, policy, now, *, runtime_ok):
        if not all(has_columns(db, table, names) for table, names in _REQUIRED.items()):
            raise ValueError('schema')
        self.now = now
        self.runtime_ok = runtime_ok
        self.latest = _latest(db)
        self.fetches = {row['url_hash']: row for row in db.execute('SELECT * FROM web_target_observations')}
        self.pending = {(url, vid, key) for url, vid, key in retries.execute("""
            SELECT requested_url,venue_id,venue_key FROM extraction_retries
            WHERE reason='pending_extraction' AND retry_state='pending'""")} if runtime_ok else set()
        self.owners = defaultdict(set)
        self.mismatched_requests = set()
        self.approval_owners = defaultdict(set)
        self.claim_receipts = {}
        self.saved = {c['claim_id']: c for c in read_claims(db)}
        self.by_source = defaultdict(list)
        self.deferred = set()
        self.invalid_confirmations = _invalid_attempts(db, now)
        self._matches(db, policy['approvals'])
        self.states, self.models, self.official, self.conflicts = {}, {}, {}, set()
        self.reconciled, self.totals, self.queues = {}, {}, {}
        self.claims = self.saved

    def check_assessment(self, db, claims, pending):
        if not self.runtime_ok and pending and db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='inventory_retirements'").fetchone():
            retired = {r[0] for r in db.execute("SELECT receipt_id FROM inventory_retirements WHERE scope='default'")}
            self.deferred = {rid for entries in pending.values() for rid, _ in entries if rid in retired}
        for claim in claims:
            if claim['claim_id'] in self.invalid_confirmations:
                claim.update(model_confirmed=False, confirmed_at=None)

    def reconcile(self, db, retries, inventory, policy):
        now = self.now
        claims, stored, self.queues = _reconciled(
            db, retries, inventory, FakeClock(now), False, policy, now, explain=self)
        self.reconciled = _latest(db)
        review = OfficialReview(inventory, claims=claims, now=now)
        _, approved = audit_approvals(policy['approvals'], review)
        report = assess(claims, stored, policy, now=now, authorization=inventory['authorization'],
                        venues=inventory['recorded_venues'], include_diagnostics=True)
        self.totals = _summary(report, review, approved, now)['totals']
        self.claims = {c['claim_id']: c for c in report['claims']}
        for candidate in report['fact_candidates']:
            for cid in official_support(candidate, self.claims, approved, now):
                self.official[cid] = digest(['candidate', candidate['candidate_id']])
        for group in report['conflicts']:
            self.conflicts.add((*identity(group), group['field'], stable_json(group['qualifiers'])))

    def _matches(self, db, approvals):
        # Equivalent to joining the normalized approval list, including its
        # duplicates, to receipts LEFT JOIN claims. No temporary SQL tables.
        multiplicity = Counter()
        for row in approvals:
            url = row['source_url']
            self.approval_owners[url].add(identity(row))
            multiplicity[identity(row), row['source_kind'], url] += 1
        receipt_ids, matched = set(), 0
        for r in db.execute("""SELECT r.receipt_id, r.venue_id, r.venue_key, r.source_kind, r.source_url,
                r.requested_url,c.claim_id,c.seen_at FROM receipts r LEFT JOIN claims c USING(receipt_id)
                ORDER BY r.rowid,c.claim_id"""):
            url, kind, key = r['source_url'], r['source_kind'], identity(r)
            cid = r['claim_id']
            if cid in self.saved:
                # read_claims exposes the latest verified observation as
                # seen_at. Preserve the original for bootstrap and time checks.
                claim = self.saved[cid]
                first = timestamp(r['seen_at'])
                claim['first_seen_at'] = r['seen_at']
                if first and first > self.now:
                    # A future claim is not yet knowable at the report clock.
                    self.invalid_confirmations.add(cid)
                    claim.update(model_confirmed=False, confirmed_at=None)
                elif claim['model_confirmed'] and claim['extraction_method'] in ('model', 'rules'):
                    confirmed = first if claim['extraction_method'] == 'model' else timestamp(claim['confirmed_at'])
                    if (cid in self.invalid_confirmations or not first or not confirmed
                            or not first <= confirmed <= self.now):
                        self.invalid_confirmations.add(cid)
                        claim.update(model_confirmed=False, confirmed_at=None)
            if kind == 'web':
                self.owners[r['requested_url']].add(key)
                if url != r['requested_url']:
                    self.mismatched_requests.add((key, url))
                    continue
            n = multiplicity[key, kind, url]
            if not n:
                continue
            matched += n
            receipt_ids.add(r['receipt_id'])
            if cid is not None:
                self.claim_receipts[cid] = r['receipt_id']
                if cid in self.saved and identity(self.saved[cid]) == key:
                    self.by_source[key, url].append(cid)
        self.counts = dict(approval_sql_rows=matched, matched_receipt_rows=len(receipt_ids),
                           matched_claim_rows=len(self.claim_receipts))
        self.owners_complete = has_columns(db, 'web_change_observations', 'requested_url venue_id venue_key')
        if self.owners_complete:
            for r in db.execute('SELECT requested_url,venue_id,venue_key FROM web_change_observations'):
                self.owners[r['requested_url']].add(identity(r))

    def _saved_direct(self, cid, receipt, auth):
        claim = self.saved[cid]
        return (self.claim_receipts[cid] == receipt['receipt_id']
                and claim['source_url'] == receipt['requested_url']
                and claim['content_hash'] == receipt['content_hash']
                and claim['source_authorization'] == auth and direct_evidence(claim, self.now))

    def stored_coverage(self, approved, targets):
        """Apply stored_coverage's root and subpage checks to the pre-reconciliation indexes."""
        from .stored_coverage import _child

        result = {key: {'subpages_for_review': 0, 'direct_claims': Counter()} for key in approved}
        registered = {url for target in targets.values() for url in target['official_urls']}
        roots, leads = set(), []
        for url, receipt in self.latest.items():
            key = identity(receipt)
            if (key not in approved or not _bound(receipt) or receipt['hash_version'] != store.FULL_HASH_VERSION
                    or receipt['source_url'] != url or receipt['final_url'] != url
                    or _recent(receipt['created_at'], self.now) != 'current'):
                continue
            parent = receipt['parent_url']
            if parent is not None:
                if parent in approved[key] and url not in registered and _child(parent, url):
                    leads.append((key, parent))
                continue
            if url not in approved[key]:
                continue
            auth = source_authorization(targets[key], url)
            if not auth or json.loads(receipt['authorization_json'] or 'null') != auth:
                continue
            roots.add((key, url))
            for cid in self.by_source[key, url]:
                field = self.saved[cid]['field']
                if field in changes.FIELDS and self._saved_direct(cid, receipt, auth):
                    result[key]['direct_claims'][field] += 1
        for key, parent in leads:
            if (key, parent) in roots:
                result[key]['subpages_for_review'] += 1
        return result

    def _fetch(self, key, url, unique, receipt):
        """Return scheduling evidence and any veto on using an older receipt."""
        matches = {}
        for mode in (None, LINK_IDENTITY):
            canonical = canonical_requested_url(url, identity_mode=mode, max_length=2000)
            row = self.fetches.get(store.digest(canonical))
            if row:
                matches[canonical] = row
        if not matches:
            if (url, *key) in self.pending:
                return 'pending_extraction', 'pending_extraction'
            return 'unobserved', None
        if (not self.owners_complete or len(matches) != 1 or not unique or self.approval_owners[url] != {key}
                or self.owners[url] - {key}):
            return 'unknown', 'unknown'
        (canonical, row), = matches.items()
        mode = row['identity_mode']
        if (mode not in (None, LINK_IDENTITY)
                or canonical_requested_url(url, identity_mode=mode, max_length=2000) != canonical):
            return 'unknown', 'unknown'
        at, state = timestamp(row['observed_at']), row['disposition']
        if not at or at > self.now:
            return 'unknown', 'unknown'
        if state not in ('empty_body', 'pending_extraction', 'empty_extraction', 'duplicate', 'applied'):
            created = timestamp(receipt['created_at']) if receipt else None
            return 'unknown', None if created and at < created else 'unknown'
        if receipt:
            created = timestamp(receipt['created_at'])
            same = bool(row['content_hash'] and row['content_hash'] == receipt['content_hash'])
            if not created:
                return 'unknown', 'unknown'
            if same and state == 'pending_extraction' and receipt['disposition'] == 'rules_only':
                return state, None
            if at < created:
                return state, None
            if same and (state == 'duplicate' or state == receipt['disposition']):
                return state, None
            if at == created or (same and state != 'pending_extraction'):
                return 'unknown', 'unknown'
        return state, state if state in ('empty_body', 'empty_extraction', 'pending_extraction') else 'missing_receipt'

    def binding_rejected(self, key, url):
        receipt = self.reconciled.get(url)
        return receipt is not None and identity(receipt) == key and not _bound(receipt)

    def describe(self, row, approval, auth, unique, approved, *, complete_inventory):
        """Attach safe claim references. Yield only latest claim paths for field comparison."""
        key, url = identity(approval), approval['source_url']
        if approval['source_kind'] != 'web':
            row.update(approved_evidence_state='blocked', direct_claims=0)
            return {'not_approved'}, []
        receipt = self.latest.get(url)
        after = self.reconciled.get(url) if approved is not None else None
        fetch, veto = self._fetch(key, url, unique, receipt)
        state = self.states.get((url, *key), 'unknown') if approved is not None else 'unknown'
        row.update(latest_fetch=fetch, direct_claims=0,
                   approved_evidence_state='blocked' if approved is False else state)
        failures = set()
        if receipt:
            failures = _receipt_failures(receipt, key, url, auth, self.now, after)
            deferred = receipt['receipt_id'] in self.deferred
            if deferred:
                failures.add('unknown')
                row['approved_evidence_state'] = 'unknown'
            disposition = _refreshed_disposition(receipt, self.now)
            row.update(latest_receipt=disposition if disposition in ('rules_only', 'empty_extraction', 'applied')
                       else 'unknown',
                       receipt_ref=digest(['receipt', receipt['receipt_id']]),
                       stored_binding=_bound(receipt), assessed_binding=_bound(after) if after and not deferred else None,
                       receipt_freshness=_recent(receipt['created_at'], self.now))
        else:
            row['latest_receipt'] = 'missing'
            if (key, url) in self.mismatched_requests:
                failures.add('url_mismatch')
            elif not veto and key in self.owners[url]:
                failures.add('missing_receipt')
            elif not veto:
                failures.add('not_collected' if self.owners_complete else 'unknown')
        paths = []
        for cid in self.by_source[key, url]:
            claim = self.claims[cid]
            rid = self.claim_receipts[cid]
            latest = bool(receipt and rid == receipt['receipt_id'])
            model, attempt = 'unknown', 'unknown'
            if approved is not None:
                model, attempt = self.models.get(cid, (model, attempt))
                # An older claim can have a different grant from the latest
                # receipt even when that receipt survived reconciliation.
                if not complete_inventory and model in ('binding_revoked', 'binding_restore_pending'):
                    model = 'unknown'
            if claim['model_confirmed'] and claim['extraction_method'] in ('model', 'rules'):
                model = 'confirmed'
            direct = bool(latest and auth and not failures and self._saved_direct(cid, receipt, auth)
                          and direct_evidence(claim, self.now))
            age = _recent(claim['seen_at'], self.now)
            field = diagnostic_field(claim['field'])
            norm = claim.get('normalization', {})
            qualifier = stable_json(norm.get('qualifiers', {}))
            conflict = (*key, field, qualifier) in self.conflicts
            item = dict(claim_ref=digest(['claim', cid]), receipt_ref=digest(['receipt', rid]),
                        latest=latest, field=field, condition_ref=digest(['condition', qualifier]),
                        model_state=model, latest_attempt=attempt, freshness=age, direct_evidence=direct,
                        candidate_ref=self.official.get(cid), current_official=cid in self.official,
                        conflict=conflict)
            row['claims'].append(item)
            if not latest:
                continue
            row['direct_claims'] += int(direct)
            reasons = set(failures)
            if veto:
                reasons.add(veto)
            if claim['source_url'] != url:
                reasons.add('url_mismatch')
            if age != 'current':
                reasons.add(age)
            if model != 'confirmed':
                reasons.add(model)
            elif not direct and not failures and age == 'current' and auth:
                reasons.add('without_direct_evidence')
            if conflict:
                reasons.add('condition_conflict')
            elif direct and approved and cid not in self.official:
                reasons.add('evidence_hold')
            paths.append((claim, item, qualifier, reasons))
        if veto:
            failures.add(veto)
        if receipt and not paths and not failures:
            failures.add('without_direct_evidence')
        if approved is None:
            row['direct_claims'] = None
        return failures, paths
