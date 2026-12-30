"""Shared automatic promotion inputs and local operator commands."""
import os
import sqlite3
from collections import Counter
from contextlib import ExitStack, closing
from pathlib import Path

from hanset_active.util.timeutil import Clock, kst_now
from hanset_active.util.urls import registrable_domain

from . import CollectError
from .config import outside
from .ground import offline_diagnostics
from .plan import assemble_targets, identity
from .private_io import json_bytes
from .promotion import assess
from .promotion_policy import MAX_APPROVALS, MAX_POLICY_BYTES, configured_policy, load_policy
from .store import candidate_changed, connect_readonly, read_claims, stored_candidates
from .targets import eligible_jobs, resolve_jobs
from .web_grants import WebGrants

POLICY_ABSENT = 'promotion_policy_absent'
AUTHORIZATION_UNAVAILABLE = 'promotion_authorization_unavailable'


def automatic_policy(settings, *, today):
    policy = configured_policy(settings, today=today)
    if policy is None:
        return load_policy(), {'warning': POLICY_ABSENT}
    return policy, {}


def current_inventory(settings, *, now, testing=False, committed_snapshot=False,
                      bounded=False, allow_missing=False, resolved=None):
    path = settings.active_dir / 'active.sqlite3'
    try:
        if path.is_symlink():
            raise ValueError
        assembled = assemble_targets(settings, now=now, testing=testing, include_watchlist=False,
                                     committed_snapshot=committed_snapshot, bounded=bounded, resolved=resolved)
        if assembled['targets_status'] != 'invalid':
            if assembled['db_status'] == 'ok':
                return assembled
            if allow_missing and assembled['db_status'] == 'missing':
                try:
                    path.lstat()
                except FileNotFoundError:
                    return assembled
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, CollectError):
        pass
    raise CollectError(AUTHORIZATION_UNAVAILABLE) from None


def assessment_inputs(inventory, *, testing):
    return {'authorization': inventory['authorization'], 'venues': inventory['recorded_venues'],
            'review_directories': inventory.get('directory_domains', ()),
            'review_complete': inventory.get('db_status') == 'ok', 'testing': testing}


def snapshot_assessment_inputs(db, inventory, *, clock, testing, work=None, reviews=()):
    """Apply current default grants to a private in-memory snapshot before reading claims."""
    if db is not None and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_receipt_scopes'").fetchone():
        db.execute('PRAGMA query_only=OFF')
        try:
            grants = WebGrants(db, 'default', complete=True, disabled=set(), testing=testing)
            jobs, _ = resolve_jobs(inventory['authorization'], search=None, db=None, clock=clock,
                                   testing=testing, lead_cache=grants.search_urls)
            eligible, _, _ = eligible_jobs(jobs, grant_scope=grants.scope, testing=testing)
            grants.reconcile(eligible, inventory, reviews)
            if work is not None:
                from .published_priority import dispatch_jobs
                # Reuse saved leads without searching or granting first-party status.
                gaps = inventory['published_gaps']
                jobs = dispatch_jobs(eligible, gaps)
                work.update(grants=grants, jobs=[{**job, 'dispatchable': True} for job in jobs
                                                if job['dispatchable'] or identity(job) not in gaps])
        finally:
            db.execute('PRAGMA query_only=ON')
    return assessment_inputs(inventory, testing=testing)


def _top_rejections(by_field):
    totals = Counter()
    for counts in by_field.values():
        for stage, key in (('claim', 'claim_exclusions'), ('value_group', 'value_group_rejections'),
                           ('pair', 'pair_vetoes')):
            for reason, count in counts[key].items():
                if count > 0:
                    totals[stage, reason] += count
    ranked = sorted(totals, key=lambda key: (-totals[key], key[1], key[0]))
    return [{'stage': stage, 'reason': reason, 'count': totals[stage, reason]}
            for stage, reason in ranked[:10]]


def run_backfill(settings, *, clock=None, testing=False):
    """Estimate candidate writes from committed snapshots without opening live SQLite files."""
    clock = clock or Clock()
    now = kst_now(clock)
    diagnostic = {'dry_run': True}
    try:
        policy, warning = automatic_policy(settings, today=now.date())
        diagnostic.update(warning)
        db = connect_readonly(settings.data_dir)
        observed, existing, inputs = [], [], {}
        if db is not None:
            with closing(db):
                db.audit_dir = settings.active_dir
                inventory = current_inventory(settings, now=now, testing=testing, committed_snapshot=True)
                inputs = snapshot_assessment_inputs(db, inventory, clock=clock, testing=testing)
                observed, existing = read_claims(db), stored_candidates(db)
        report = assess(observed, existing, policy, now=now, include_diagnostics=True, **inputs)
        candidates = report['fact_candidates']
        prior = {row['candidate_id']: row for row in existing}
        return {**diagnostic, 'state': 'ok', 'reason': 'ok', 'claims_assessed': len(report['claims']),
                'claims_eligible': sum(item['promotion_eligible'] for item in report['claims']),
                'new_candidates': sum(row['candidate_id'] not in prior for row in candidates),
                'changed_candidates': sum(candidate_changed(row, prior[row['candidate_id']])
                                          for row in candidates if row['candidate_id'] in prior),
                'fact_candidates_total': len(candidates), 'conflict_groups': len(report['conflicts']),
                'facts_total': len(report['facts']), 'exclusions': report['eligibility_reason_counts'],
                'by_field': report['by_field'], 'top_rejection_reasons': _top_rejections(report['by_field'])}
    except CollectError as error:
        return {**diagnostic, 'state': 'error', 'reason': error.reason}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return {**diagnostic, 'state': 'error', 'reason': 'state_corrupt'}


def _draft_path(settings, path):
    try:
        raw = Path(path).absolute()
        if any(part.is_symlink() for part in (raw, *raw.parents)):
            raise ValueError
        resolved = outside(raw)
        reserved = {settings.data_dir / 'promotion_policy.json'}
        override = os.environ.get('HANSET_COLLECT_PROMOTION_POLICY')
        if override:
            reserved.add(Path(override))
        if resolved in {item.resolve() for item in reserved} or resolved.exists():
            raise ValueError
        return resolved
    except (OSError, ValueError, RuntimeError, CollectError):
        raise CollectError('promotion_draft_path_refused') from None


def _write_draft(path, data):
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(path.anchor, flags)
        stack.callback(os.close, parent)
        for part in path.parts[1:-1]:
            parent = os.open(part, flags, dir_fd=parent)
            stack.callback(os.close, parent)
        try:
            fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=parent)
        except FileExistsError:
            raise CollectError('promotion_draft_path_refused') from None
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError:
            os.unlink(path.name, dir_fd=parent)
            raise


def _proposal_rows(review, targets):
    from .official_review import ProposalDecision

    rows = {}
    for target in targets:
        key = identity(target)
        for url in target['official_urls']:
            decision = review.proposal(target, url)
            if decision is None or target.get('review_only') and decision.eligible:
                continue
            candidate = (*key, decision.source)
            previous = rows.get(candidate)
            if previous is None or decision.priority < previous.priority:
                rows[candidate] = decision

    # Evidence selects among authorized URLs and never adds a new candidate.
    preferred = {(vid, key, registrable_domain(url)) for (vid, key, url), decision in rows.items()
                 if decision.code == 'direct_claim_page'}
    approvals, reviews, skipped = [], [], []
    for (vid, key, url), decision in sorted(rows.items()):
        if not decision.reportable:
            continue
        domain = registrable_domain(url)
        if decision.code == 'official_homepage' and (vid, key, domain) in preferred:
            decision = ProposalDecision(url, 'prefer_claim_page', decision.direct)
        metadata = {'venue_name': review.venues[vid, key]['name'],
                    'reason_code': decision.code, 'reason': decision.reason}
        if not decision.eligible:
            skipped.append({**metadata, 'approval_index': None, 'decision': 'skipped',
                            'venue_key': key, 'source_url': url})
            continue
        reviews.append({**metadata, 'approval_index': len(approvals), 'decision': 'proposed'})
        approvals.append({'venue_id': vid, 'venue_key': key, 'source_url': url,
                          'source_kind': 'web', 'registrable_domain': domain, 'document_origin_group': domain,
                          'domain_boundary_reviewed': False, 'approved_at': ''})
    return approvals, reviews + skipped


@offline_diagnostics()
def run_policy_propose(settings, *, out, clock=None):
    """Draft exact first-party approvals for operator review."""
    try:
        path = _draft_path(settings, out)
        from .official_review import OfficialReview, proposal_evidence
        now = kst_now(clock or Clock())
        inventory = current_inventory(settings, now=now, bounded=True)
        # Classify rejected directory registrations for the private draft only.
        # Their URLs must never enter the live authorization or produce approvals.
        from .config import official_site
        targets = list(inventory['authorization'])
        for old in inventory.get('previous_authorization', ()):
            excluded = [u for u in old['official_urls'] if not official_site(
                u, directories=inventory['directory_domains'])]
            if excluded:
                targets.append(dict(old, official_urls=excluded, review_only=True))
        inventory = dict(inventory, authorization=targets)
        review = OfficialReview(inventory, claims=proposal_evidence(settings), now=now, proposal=True)
        approvals, reviews = _proposal_rows(review, targets)
        if reviews:
            data = json_bytes({'schema_version': 1, 'approvals': approvals, 'reviews': reviews})
            if len(approvals) > MAX_APPROVALS or len(data) > MAX_POLICY_BYTES:
                raise CollectError('promotion_draft_too_large')
            _write_draft(path, data)
        return {'state': 'ok', 'reason': 'ok', 'targets': len(targets), 'proposed_approvals': len(approvals)}
    except CollectError as error:
        return {'state': 'error', 'reason': error.reason}
    except OSError:
        return {'state': 'error', 'reason': 'promotion_draft_write_failed'}
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        return {'state': 'error', 'reason': 'state_corrupt'}
