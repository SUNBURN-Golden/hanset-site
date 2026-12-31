"""Read-only public coverage, identity and change-detection diagnostics.

The site builder is the authority on what Finder can display. In particular,
a CSV number is not a public price and a generic schedule is not Sunday proof.
No URL, evidence, private identifier or candidate value belongs in this report.
"""
from collections import Counter, defaultdict
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, time, timedelta
import functools
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

from hanset_active.config import REPO_ROOT
from hanset_active.util.timeutil import KST, kst_now
from hanset_active.util.urls import is_excluded
from . import CollectError, changes, ops_health, target_inventory
from .change_feeds import _mapping
from .config import DEFAULT_MODEL, CollectSettings
from .diagnostic_db import ledger
from .ground import offline_diagnostics
from .normalize import normalize_value, stable_json
from .official_review import OfficialReview, _public, audit_approvals, policy_approval_reasons, public_evidence
from .plan import digest, identity
from .private_io import read, read_json
from .promotion import timestamp
from .promotion_ops import current_inventory
from .promotion_policy import configured_policy, load_policy, resolve_policy
from .safety import evidence_rejection
from .schedules import DATA
from .stored_coverage import inspect_saved
from .targets import source_authorization


def register(modes):
    gaps = modes.add_parser('gaps', help='Audit published Finder coverage without fetching or writing')
    gaps.add_argument('--published', action='store_true', required=True)
    gaps.add_argument('--explain', action='store_true', help='Trace approvals to published fields using local records')
    gaps.add_argument('--dist', type=Path, help='Also compare against the Finder cards of a local release')
    inventory = modes.add_parser('inventory', help='Snapshot full authorization counts and anonymized target IDs')
    inventory.add_argument('--previous', type=Path, help='Prior inventory JSON for a target-by-target comparison')
    for command in (gaps, inventory):
        command.add_argument('--json', action='store_true', help='Compact JSON')


def dispatch(args):
    try:
        settings = CollectSettings(active_dir=args.data_dir, model=DEFAULT_MODEL)
        now = kst_now()
        if getattr(args, 'explain', False):
            result = explain_report(settings, now, dist=args.dist)
        else:
            try:
                inventory = current_inventory(settings, now=now, bounded=True)
            except CollectError:
                if args.collect_command == 'inventory':
                    raise
                inventory = None  # Retain public metrics but never count DB outages as removals.
            if args.collect_command == 'inventory':
                result = target_inventory.report(settings, inventory, now.date(), args.previous)
            else:
                result = report(settings, inventory, now.date(), dist=args.dist)
    except _INPUT_ERRORS:
        # Builder errors may include a venue name. Never forward exception text.
        result = {'state': 'error', 'reason': 'diagnostic_input_unavailable'}
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2, sort_keys=True))
    return 0 if result['state'] == 'ok' else 2


def _builder():
    # Import the same release evidence gates without invoking main() or creating dist.
    sys.path.insert(0, str(REPO_ROOT / 'site'))
    try:
        import build_site
        return build_site
    finally:
        sys.path.pop(0)


def _age(checked, today, threshold):
    days = (today - checked).days if checked and checked <= today else None
    status = ('unknown' if days is None else 'stale' if days > threshold
              else 'due_soon' if days >= threshold - 14 else 'fresh')
    return {'days': days, 'state': status, 'checked_on': checked.isoformat() if days is not None else None}


def _public_fields(site, v, today, numeric, *, core_only=False):
    price = site.headline_publication(v, today)
    sunday, evidence = site.resolve_sunday(v, today)
    core = {'price_verified': bool(price), 'sunday_verified': sunday != 'unk'}
    if core_only:
        return core
    dates = {'venue': v['last_verified'], 'price': price.checked_on if price else None,
             'sunday': evidence.checked_on if sunday != 'unk' else None,
             'access': None, 'booking': None, 'hours': None}
    # Keep individual field/scope dates. Report the earliest when several
    # supported rows exist so that a new observation cannot hide an old one.
    for key, value in v['facts']:
        label = key.lower()
        if label.startswith('hours') or label in ('class times', 'timetable'):
            field = 'hours'
        elif label in ('who can use', 'entry', 'non-guests', 'hotel guests') and not site.access_conflict(v):
            field = 'access'
        elif label in ('booking', 'request'):
            field = 'booking'
        else:
            continue
        for part in site.publication_clauses(key, value):
            if field == 'hours' and not re.search(r'\d{1,2}:\d{2}|\b24\s*(?:hours?|h|/7)\b', part, re.I):
                continue
            claim = site.resolve_publication(v, key, part, today)
            if claim and (dates[field] is None or claim.checked_on < dates[field]):
                dates[field] = claim.checked_on
    checks = {field: _age(checked, today, site.STALE_DAYS) for field, checked in dates.items()}
    return {
        'site_slug': v['slug'], 'days_since_check': checks['venue']['days'], 'checks': checks,
        'csv_price_present': numeric, 'headline_bound': bool(v['price_key']),
        'price_gap_reason': (None if price else 'csv_missing' if not numeric
                             else 'unbound' if not v['price_key'] else 'evidence_missing'),
        **core, 'hours_verified': bool(dates['hours']),
        'access_verified': bool(dates['access']), 'booking_verified': bool(dates['booking']),
        'sunday': sunday, 'sunday_conflict': sunday == 'unk' and bool(evidence),
        'missing_fields': [f for f, d in dates.items() if f != 'venue' and d is None],
    }


def _published(today, *, core_only=False, details=None):
    site = _builder()
    venues, *_ = site.load(today)
    prices = set()
    if not core_only:
        for kind, key in (('boxes', 'drop_in_price_krw'), ('saunas', 'price_krw')):
            prices.update((kind, row['name']) for row in site.read_csv(kind + '.csv') if site.won(row[key]))
    rows = {}
    for venue in venues:
        slug = venue['slug']
        if (not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', slug) or evidence_rejection(slug)
                or re.search(r'(?:\d-?){8}', slug) or slug in rows or is_excluded(slug, venue['name'])):
            raise ValueError
        if details is not None:
            details[slug] = venue
        numeric = (venue['c']['csv'], venue['name']) in prices
        rows[slug] = _public_fields(site, venue, today, numeric, core_only=core_only)
    return rows


class _Cards(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cards = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'article' and 'venue-card' in attrs.get('class', '').split():
            slug = attrs['data-slug']
            if slug in self.cards:
                raise ValueError
            self.cards[slug] = (attrs['data-price'], attrs['data-sunday'], attrs['data-date'])


def _compare_html(rows, dist):
    parser = _Cards()
    parser.feed(read(dist / 'finder' / 'index.html').decode())
    parser.close()
    for slug, row in rows.items():
        row['html_matches'] = parser.cards.get(slug) == (
            str(int(row['price_verified'])), row['sunday'], row['checks']['venue']['checked_on'] or '')
    return {'cards': len(parser.cards), 'extra_cards': len(parser.cards.keys() - rows.keys()),
            'missing_or_changed': sum(not row['html_matches'] for row in rows.values())}


def _twin(settings, *, strict=False):
    with ledger(settings.twin_dir / 'twin.sqlite3') as db:
        if db is None:
            return None
        branches = {}
        for key, ref, branch in db.execute("""SELECT substr(c.subject_ref,8),c.branch_id,e.entity_id
            FROM candidate_branches c LEFT JOIN entities e
            ON e.entity_id=c.branch_id AND e.entity_type='branch'
            WHERE c.subject_ref LIKE 'active:%'"""):
            # An unresolved candidate has no branch_id. A dangling reference
            # must not turn an ambiguous branch into two unassigned venues.
            if strict and (key in branches or (ref is not None and (not branch or ref != branch))):
                raise ValueError
            branches[key] = branch
        return branches


def _duplicates(identities, twin):
    keys = Counter(key for _, key in identities)
    branches = Counter(twin.get(key) for _, key in identities) if twin else {}
    return ({key for key, count in keys.items() if count > 1},
            {branch for branch, count in branches.items() if branch and count > 1})


# current_inventory calls published_priority.load and authorize. Both must
# see the same Finder decisions and saved claims as the two detail tables.
@dataclass(frozen=True)
class _InventoryInputs:
    mapping: dict
    rows: dict
    twin: dict | None
    claims: tuple


_inventory_inputs = ContextVar('published_inventory_inputs', default=None)


def _sources(settings, inventory, mapped, today, *, resolved=None, now=None, claims=None):
    focus = [t for t in inventory['authorization'] if identity(t) in mapped]
    # Inspect all owners for collisions but only the mapped targets for coverage.
    if claims is None and (snapshot := _inventory_inputs.get()) is not None:
        claims = snapshot.claims
    if claims is None:
        claims = public_evidence(settings, focus)
    review = OfficialReview(inventory, claims=claims, now=now or min(kst_now(), datetime.combine(today, time.max, KST)))
    candidates = {}
    for target in focus:
        candidates[identity(target)] = sum(bool(review.reason(target, url)) for url in target['official_urls'])
    approved = defaultdict(set)
    try:
        policy = resolved if resolved is not None else configured_policy(settings, today=today)
    except CollectError:
        return candidates, approved, 'invalid'
    if policy is None:
        return candidates, approved, 'absent'
    audit, current = audit_approvals(policy['approvals'], review)
    for row in policy['approvals']:
        if row['source_url'] in current:
            approved[identity(row)].add(row['source_url'])
    return candidates, approved, 'partial' if audit['blocked'] else 'present'


def _baselines(settings):
    with ledger(settings.data_dir / 'collector.sqlite3') as db:
        return _baseline_rows(db)


def _baseline_rows(db, *, holds=None):
    if not changes.has_schema(db):
        return None
    rows = defaultdict(list)
    for r in db.execute("""SELECT b.venue_id,b.venue_key,b.field,b.qualifier_key,b.source_identity,
            b.target_fingerprint,b.state,b.last_event_id,b.observed_at,b.value_json,b.comparison_key,
            o.final_url,o.processed,
            EXISTS (SELECT 1 FROM web_change_observations newer
                    WHERE newer.venue_id=b.venue_id AND newer.venue_key=b.venue_key
                    AND newer.source_identity=b.source_identity AND newer.observed_seq>b.observed_seq) AS newer
            FROM web_change_baselines b LEFT JOIN web_change_observations o
              ON b.source_observation_id=o.observation_id AND b.venue_id=o.venue_id AND b.venue_key=o.venue_key
              AND b.source_identity=o.requested_url AND b.target_fingerprint=o.target_fingerprint"""):
        if r['field'] in changes.FIELDS:
            rows[identity(r)].append(r)
    if holds is None:
        holds = changes.source_conflicts(db) | set(changes.review_holds(db))
    return rows, holds, changes.needs_rebaseline(db)


def _coverage(row, key, target, approved, baselines, today):
    if baselines is None or not key:
        row.update(active_baselines=None, unwatched_fields=None, first_evidence_review=[])
        return
    all_rows, holds, needs_rebaseline = baselines
    entries = all_rows[key]
    active = [r for r in entries if r['state'] == 'active']
    watched, proposals = set(), set()
    for entry in active:
        url = entry['source_identity']
        auth = target and source_authorization(target, url, entry['final_url'])
        if not auth or auth['target_fingerprint'] != entry['target_fingerprint'] or needs_rebaseline:
            continue
        field = entry['field']
        if (*key, field, entry['qualifier_key']) in holds:
            continue
        watched.add(field)
        # A first observed value produces no change event. Point operators at
        # the *field* only. Never treat a baseline as a fact or as Sunday proof.
        public = {'price_day_pass': 'price', 'hours': 'hours'}.get(field)
        if (public not in row['missing_fields'] or url not in approved or entry['last_event_id']
                or entry['processed'] != 1 or entry['final_url'] != url or entry['newer']):
            continue
        at = datetime.fromisoformat(entry['observed_at'])
        if at.tzinfo and 0 <= (today - at.astimezone(KST).date()).days <= 90:
            proposals.add(public)
    row.update(active_baselines=len(active), needs_rebaseline=len(entries) - len(active),
               unwatched_fields=sorted(set(changes.FIELDS) - watched),
               first_evidence_review=sorted(proposals))


def _priority(row):
    fields = row['missing_fields']
    if 'price' in fields and 'sunday' in fields:
        return 1
    if any(c['state'] in ('due_soon', 'stale') for c in row['checks'].values()):
        return 2
    if 'price' in fields or 'sunday' in fields:
        return 3
    if fields:
        return 4
    return 5


def report(settings, inventory, today, *, dist=None):
    rows = _published(today)
    mapping = defaultdict(list)
    has_mapping = (settings.data_dir / 'site_slug_map.json').exists()
    for key, slug in _mapping(settings.data_dir).items():
        mapping[slug].append(key)
    candidates, approved = {}, {}
    policy_status = 'unknown'
    identities = {key for slug, keys in mapping.items() if slug in rows for key in keys}
    if inventory is not None:
        candidates, approved, policy_status = _sources(settings, inventory, identities, today)
    return _report(settings, inventory, today, dist, rows, mapping, has_mapping, candidates, approved,
                   policy_status, _twin(settings), _baselines(settings))


def _report(settings, inventory, today, dist, rows, mapping, has_mapping, candidates, approved,
            policy_status, twin, baselines, *, inputs=None, evidence=None):
    targets = {identity(t): t for t in inventory['authorization']} if inventory else {}
    by_id = dict(identity(v) for v in inventory['recorded_venues']) if inventory else {}
    identities = {key for slug, keys in mapping.items() if slug in rows for key in keys}
    duplicate_keys, duplicate_branches = _duplicates(identities, twin)
    twin_unknown = inputs is not None and twin is None
    reviewable = {}
    for slug, row in rows.items():
        keys = mapping.get(slug, ())
        key = keys[0] if len(keys) == 1 else None
        target = targets.get(key)
        target_known = inventory is not None and key is not None and (target is not None or not twin_unknown)
        branch = twin.get(key[1]) if twin is not None and key else None
        identity_conflict = bool(key and (key[1] in duplicate_keys or by_id.get(key[0], key[1]) != key[1]))
        row.update(
            venue_identity_mapped=bool(key) if has_mapping else None,
            identity_conflict=identity_conflict,
            twin_mapped=bool(branch) if twin is not None and key else None,
            twin_duplicate=None if twin_unknown else branch in duplicate_branches,
            current_target=bool(target) if target_known else None,
            collector_official_urls=bool(target and target['official_urls']) if target_known else None,
            urls_for_review=candidates.get(key, 0) if target_known else None,
            official_source_available=bool(approved.get(key)) if target_known else None,
        )
        ambiguous = twin_unknown or identity_conflict or row['twin_duplicate']
        missing = sum(not row[field + '_verified'] for field in ('price', 'sunday'))
        row['collection_priority'] = 2 - missing if missing and not ambiguous and approved.get(key) else None
        if not ambiguous and approved.get(key):
            reviewable[key] = row
        try:
            _coverage(row, key, target, () if ambiguous else approved.get(key, ()), baselines, today)
        except _INPUT_ERRORS:
            if inputs is None:
                raise
            inputs['baselines'] = 'incompatible'
            _coverage(row, key, target, (), None, today)
        if inventory is None:
            row['unwatched_fields'] = None
        if not has_mapping:
            reason, action = 'mapping_unavailable', 'check_mapping'
        elif not key:
            reason, action = 'duplicate_mapping' if keys else 'unmapped', 'review_identity'
        elif identity_conflict:
            reason, action = 'identity_conflict', 'review_identity'
        elif row['twin_duplicate']:
            reason, action = 'duplicate_twin_branch', 'review_identity'
        elif inventory is None:
            reason, action = 'inventory_unavailable', 'check_inventory'
        elif not target_known:
            reason, action = 'unknown', 'review_identity'
        elif not target:
            reason, action = 'not_targeted', 'review_authorization'
        elif not row['urls_for_review']:
            reason, action = 'no_official_candidate', 'verify_ownership'
        elif not row['official_source_available']:
            reason, action = 'not_approved', 'review_source'
        elif twin_unknown:
            reason, action = 'unknown', 'review_identity'
        elif row['first_evidence_review']:
            reason, action = None, 'review_first_evidence'
        elif row['csv_price_present'] and not row['price_verified'] and row['sunday_verified']:
            reason, action = 'price_not_publishable', 'review_price_evidence'
        elif row['sunday_conflict']:
            reason, action = 'sunday_conflict', 'review_sunday'
        else:
            reason, action = None, 'recheck_official' if _priority(row) < 5 else 'monitor'
        row.update(priority=_priority(row), blocking_reason=reason, recommended_action=action)
    saved = {}
    review_urls = {k: approved[k] for k in reviewable}
    if inputs is None:
        saved = inspect_saved(settings, review_urls, targets, min(kst_now(), datetime.combine(today, time.max, KST)))
    elif evidence and review_urls:
        try:
            saved = evidence.stored_coverage(review_urls, targets)
        except _INPUT_ERRORS:
            inputs['stored_coverage'] = 'snapshot_unavailable'
    for row in rows.values():
        row['stored_coverage'] = None
    for key, coverage in saved.items():
        reviewable[key]['stored_coverage'] = coverage
    ordered = sorted(rows.values(), key=lambda r: (r['priority'], -len(r['missing_fields']), r['site_slug']))
    summary = {
        'stored_coverage': {
            'state': 'unavailable' if twin_unknown else 'held' if not reviewable else 'ok' if saved else 'unavailable',
            'approved_venues': None if twin_unknown else len(reviewable),
            'subpages_for_review': sum(c['subpages_for_review'] for c in saved.values()),
            'venues_with_direct_claims': Counter(f for c in saved.values() for f in c['direct_claims']),
        },
        'published': len(rows), 'price_gap': sum(not r['price_verified'] for r in ordered),
        'sunday_unknown': sum(not r['sunday_verified'] for r in ordered),
        'sunday_open': sum(r['sunday'] == 'yes' for r in ordered),
        'sunday_closed': sum(r['sunday'] == 'no' for r in ordered),
        'double_gap': sum(r['priority'] == 1 for r in ordered),
        'unmapped': len(rows.keys() - mapping.keys()) if has_mapping else None,
        'duplicate_mappings': sum(len(mapping[s]) > 1 for s in rows.keys() & mapping.keys()),
        'nonpublic_mappings': len(mapping.keys() - rows.keys()),
        'identity_conflicts': sum(r['identity_conflict'] for r in ordered),
        'twin_duplicate_venues': None if twin_unknown else sum(r['twin_duplicate'] for r in ordered),
        'stale_fields': Counter(f for r in ordered for f, c in r['checks'].items() if c['state'] == 'stale'),
        'due_soon_fields': Counter(f for r in ordered for f, c in r['checks'].items() if c['state'] == 'due_soon'),
    }
    for name in ('csv_price_present', 'headline_bound', 'venue_identity_mapped', 'twin_mapped',
                 'current_target', 'collector_official_urls', 'official_source_available'):
        summary[name] = sum(r[name] is True for r in ordered) if any(r[name] is not None for r in ordered) else None
    if baselines is not None and has_mapping:
        summary.update(active_baselines=sum(r['active_baselines'] or 0 for r in ordered),
                       venues_with_baselines=sum(bool(r['active_baselines']) for r in ordered),
                       unwatched_fields=(Counter(f for r in ordered for f in (r['unwatched_fields'] or ()))
                                         if inventory is not None else None),
                       no_dedicated_detector=['sunday', 'access', 'booking'],
                       baseline_version_outdated=baselines[2])
    if dist:
        try:
            summary['finder_html'] = _compare_html(rows, dist)
        except _INPUT_ERRORS:
            if inputs is None:
                raise
            inputs['finder_html'] = 'invalid'
    return {'state': 'ok', 'as_of': today.isoformat(), 'summary': summary, 'venues': ordered,
            'sources': {'mapping': has_mapping, 'inventory': inventory is not None, 'policy': policy_status,
                        'twin': twin is not None, 'baselines': baselines is not None},
            'official_priority': [r['site_slug'] for r in ordered if r['recommended_action'] == 'recheck_official'],
            'rights': 'internal_review_only', 'auto_publish_to_site': False}


_INPUT_ERRORS = (CollectError, OSError, sqlite3.Error, ValueError, TypeError, AttributeError,
                 KeyError, IndexError, OverflowError, RecursionError, SystemExit, ImportError)
_PUBLIC = {'price_day_pass': 'price', 'hours': 'hours', 'closures': 'closures'}
_BLOCKERS = (
    'identity_conflict', 'duplicate_mapping', 'duplicate_twin_branch', 'unmapped', 'not_published',
    'target_removed', 'url_not_authorized', 'authorization_changed', 'binding_revoked',
    'duplicate_source_url', 'not_approved', 'url_mismatch',
    'not_collected', 'empty_body', 'empty_extraction', 'missing_receipt',
    'pending_extraction', 'reserved', 'awaiting_model', 'retry_pending', 'source_changed',
    'value_mismatch', 'grounding_quarantined', 'binding_restore_pending', 'review_required',
    'stale', 'without_direct_evidence', 'condition_conflict', 'evidence_hold', 'slot_conflict',
    'not_displayable',
)
_OUTCOMES = ('reflected', 'publication_pending', 'publication_failed', 'superseded', 'same_public_value',
             'same_prior_value', 'first_observation', 'publication_review_required', 'unknown')


def _result(row, reasons, *, extra=()):
    """Only verified blockers on the chosen path participate in the first failure."""
    first = next((reason for reason in _BLOCKERS if reason in reasons), None)
    primary = first or next((reason for reason in _OUTCOMES if reason in reasons), 'unknown')
    all_reasons = set(reasons) | set(extra) | {primary}
    row.update(primary_result=primary, first_failure=first,
               reasons=[reason for reason in _BLOCKERS + _OUTCOMES if reason in all_reasons])


def _projection():
    # publish_inputs imports the builder and release_manifest by their script names.
    _builder()
    ops_health.release_module()
    from scripts import publish_inputs
    return publish_inputs


def _scope(row):
    return tuple(row[name] for name in changes.SCOPE)


def _comparable(observation, field, qualifier):
    values = set()
    for entry in json.loads(observation['values_json']):
        if entry['field'] != field:
            continue
        # A missing scope is neither this scope nor proof of a different one.
        original = entry['qualifier_key']
        conditions = json.loads(original)
        if not isinstance(conditions, dict) or stable_json(conditions) != original:
            raise ValueError
        if original != qualifier:
            continue
        if entry.get('reason') or entry['value_json'] != entry['comparison_key']:
            raise ValueError
        value = json.loads(entry['value_json'])
        if field != 'closures':
            value = {**conditions, 'hours' if field == 'hours' else 'amount': value}
        norm = normalize_value(field, value)
        if (norm['reason'] or norm['comparison_key'] != entry['comparison_key']
                or stable_json(norm['qualifiers']) != qualifier):
            raise ValueError
        values.add(entry['comparison_key'])
    if len(values) > 1:
        raise ValueError
    return next(iter(values)) if len(values) == 1 else None


class _History:
    """Compare only observations from the same authorized source and exact scope."""

    _REQUIRED = {
        'web_change_observations': 'observed_seq observation_id requested_url final_url source_identity venue_id '
                                   'venue_key target_fingerprint content_hash observed_at processed values_json '
                                   'day diagnostic detector_version normalizer_version',
        'web_change_baselines': 'field qualifier_key value_kind value_json comparison_key last_event_id state observed_seq',
        'web_change_events': 'change_id field qualifier_key event_seq new_observation_id',
        'web_change_metadata': 'key value',
    }

    def __init__(self, now):
        self.now = now
        self.baselines, self.events = {}, {}
        self.observations = defaultdict(list)
        self.conflicts, self.holds, self.transitions, self.earliest = set(), {}, set(), {}
        self.event_holds = {}
        self.available = False

    def read_baselines(self, db):
        from .policy_audit import has_columns

        # Preserve each proven veto even if the other check, the version
        # check or a later history read fails.
        try:
            if changes.has_schema(db):
                self.conflicts = changes.source_conflicts(db)
            else:
                # source_conflicts skips stores without the metadata table.
                # Surviving active rows can still prove a veto, never a link.
                self.conflicts = {tuple(r) for r in db.execute("""
                    SELECT venue_id,venue_key,field,qualifier_key FROM web_change_baselines
                    WHERE state='active' GROUP BY venue_id,venue_key,field,qualifier_key
                    HAVING count(DISTINCT comparison_key)>1""")}
        finally:
            self.holds = changes.review_holds(db)
        if not all(has_columns(db, table, names) for table, names in self._REQUIRED.items()):
            return None
        return _baseline_rows(db, holds=self.conflicts | self.holds.keys())

    def load(self, db, projection, claims, inventory):
        self.reseeded = bool(int(changes.metadata(db).get('rebaseline_generation', 0)))
        self.baselines = {_scope(b): b for b in db.execute(
            "SELECT * FROM web_change_baselines WHERE state='active' AND value_kind='observation'")}
        self.transitions = {_scope(e) for e in db.execute('SELECT * FROM web_change_events')}
        for o in db.execute('SELECT * FROM web_change_observations ORDER BY observed_seq'):
            self.observations[identity(o), o['source_identity']].append(o)
        # bootstrap_baselines authorizes historical claims against the
        # current targets, even when the receipt has an old or absent grant.
        targets = {identity(t): t for t in inventory['authorization']} if inventory else {}
        for c in claims:
            target = targets.get(identity(c))
            if not target or not changes.eligible(c):
                continue
            auth = changes._authorized([target], c)
            item = changes.normalized_claim(c) if auth else None
            if item and not item['reason']:
                key = (*identity(c), c['field'], item['qualifier_key'],
                       auth['source_identity'], auth['target_fingerprint'])
                at = timestamp(c['first_seen_at'])
                if not at:
                    self.transitions.add(key)
                elif key not in self.earliest or at < self.earliest[key][0]:
                    self.earliest[key] = (at, c['claim_id'])
                elif at == self.earliest[key][0]:
                    # Distinct receipts can have the same timestamp. The
                    # observation cannot prove which claim seeded the scope.
                    self.earliest[key] = (at, None)
        ids = {b['last_event_id'] for b in self.baselines.values() if b['last_event_id']}
        if ids:
            # #205 re-verifies the official evidence at publication time and
            # returns (rows, holds). Held rows are excluded: a transition whose
            # claim no longer has direct evidence must never count as reflected.
            rows, holds = projection.current_events(db, ids, self.now.date(), self.now)
            self.events, self.event_holds = rows, holds
        else:
            self.events, self.event_holds = {}, {}
        self.available = True

    def compare(self, claim, qualifier, auth, output, reasons):
        field, url = claim['field'], claim['requested_url']
        scope = (*identity(claim), field, qualifier)
        hold = self.holds.get(scope)
        if scope in self.conflicts or hold == 'within_observation_conflict':
            output['conflict'] = True
            reasons.add('condition_conflict')
        if hold and hold != 'within_observation_conflict':
            reasons.add('evidence_hold')
        if not self.available:
            reasons.add('unknown')
            return None
        if not auth or scope in self.conflicts or scope in self.holds:
            return None
        scope += (url, auth['target_fingerprint'])
        base = self.baselines.get(scope)
        history = self.observations[identity(claim), url]
        if not base:
            return None
        if not history or not timestamp(base['observed_at']):
            raise ValueError
        latest = history[-1]
        at = timestamp(latest['observed_at'])
        if (not at or not timedelta() <= self.now - at <= timedelta(days=90)
                or latest['observation_id'] != base['source_observation_id']
                or latest['observed_seq'] != base['observed_seq'] or latest['observed_at'] != base['observed_at']
                or latest['requested_url'] != url or latest['final_url'] != url or latest['processed'] != 1
                or latest['target_fingerprint'] != auth['target_fingerprint']
                or latest['content_hash'] != claim['content_hash'] or latest['day'] != at.astimezone(KST).date().isoformat()
                or latest['detector_version'] != changes.DETECTOR_VERSION
                or latest['normalizer_version'] != changes.NORMALIZER_VERSION
                or _comparable(latest, field, qualifier) != base['comparison_key']
                or base['value_json'] != base['comparison_key']
                or base['comparison_key'] != claim['normalization'].get('comparison_key')):
            reasons.add('unknown')
            return None
        prior = None
        ambiguous = self.reseeded
        for obs in reversed(history[:-1]):
            observed = timestamp(obs['observed_at'])
            if (not observed or observed >= at or obs['processed'] != 1 or obs['requested_url'] != url
                    or obs['final_url'] != url or obs['target_fingerprint'] != auth['target_fingerprint']
                    or obs['day'] != observed.astimezone(KST).date().isoformat()
                    or obs['detector_version'] != changes.DETECTOR_VERSION
                    or obs['normalizer_version'] != changes.NORMALIZER_VERSION):
                ambiguous = True
                break
            prior = _comparable(obs, field, qualifier)
            if prior is not None:
                break
        if prior is not None:
            same = prior == base['comparison_key']
            output.update(prior_comparison='same' if same else 'different',
                          observation_state='repeat' if same else 'changed')
        elif (not ambiguous and not base['last_event_id'] and scope not in self.transitions
              and self.earliest.get(scope) == (at, claim['claim_id']) and not latest['diagnostic']
              and 'condition_conflict' not in reasons):
            output.update(prior_comparison='no_prior', observation_state='first')
        if base['last_event_id'] in self.event_holds:
            # The publication-time official-evidence gate holds this change.
            reasons.add('publication_review_required')
            return None
        event = self.events.get(base['last_event_id'])
        if (event and _scope(event) == scope and event['requested_url'] == event['final_url'] == url
                and event['new_value_json'] == base['value_json']
                and event['new_comparison_key'] == base['comparison_key']
                and event['detector_version'] == changes.DETECTOR_VERSION
                and event['normalizer_version'] == changes.NORMALIZER_VERSION
                and (observed := timestamp(event['observed_at'])) and observed <= at
                and event['checked'] == observed.astimezone(KST).date().isoformat()
                and any(o['observation_id'] == event['new_observation_id'] and o['observed_at'] == event['observed_at']
                        for o in history)):
            return event
        return None

    def verify_change(self, event, *, field, qualifier, auth):
        """Re-apply compare()'s baseline/observation/event checks to one change.

        A shared slot combines several sources. Each co-supporting member must
        pass the same observation verification as the primary event, on demand
        and independent of field iteration order. Read-only over loaded indexes.
        """
        if not self.available or not auth or not event:
            return False
        url = event['requested_url']
        scope = (*identity(event), field, qualifier, url, auth['target_fingerprint'])
        base = self.baselines.get(scope)
        history = self.observations[identity(event), url]
        if not base or not history or not timestamp(base['observed_at']):
            return False
        latest = history[-1]
        at = timestamp(latest['observed_at'])
        if (not at or not timedelta() <= self.now - at <= timedelta(days=90)
                or latest['observation_id'] != base['source_observation_id']
                or latest['observed_seq'] != base['observed_seq'] or latest['observed_at'] != base['observed_at']
                or latest['requested_url'] != url or latest['final_url'] != url or latest['processed'] != 1
                or latest['target_fingerprint'] != auth['target_fingerprint']
                or latest['detector_version'] != changes.DETECTOR_VERSION
                or latest['normalizer_version'] != changes.NORMALIZER_VERSION
                or _comparable(latest, field, qualifier) != base['comparison_key']
                or base['value_json'] != base['comparison_key']
                or base['comparison_key'] != event['new_comparison_key']):
            return False
        return (_scope(event) == scope and event['requested_url'] == event['final_url'] == url
                and event['new_value_json'] == base['value_json']
                and event['detector_version'] == changes.DETECTOR_VERSION
                and event['normalizer_version'] == changes.NORMALIZER_VERSION
                and (observed := timestamp(event['observed_at'])) and observed <= at
                and event['checked'] == observed.astimezone(KST).date().isoformat()
                and any(o['observation_id'] == event['new_observation_id'] and o['observed_at'] == event['observed_at']
                        for o in history))


class _Display:
    """Use raw templates for slot selection, built claims for what is actually visible."""

    def __init__(self, venues, today, projection, proof, history=None):
        self.site, self.venues, self.today = _builder(), venues, today
        self.projection, self.proof, self.history = projection, proof, history
        self.en = read_json(self.site.ROOT / 'content/venues_en.json')
        self.rows = defaultdict(list)
        for kind in ('saunas', 'boxes'):
            for r in self.site.read_csv(kind + '.csv'):
                self.rows[kind, r['name']].append(r)

    def _visible(self, v, field, key, row):
        site, today = self.site, self.today
        if field == 'closures':
            entry = site.active_closed(today).get(v['slug'])
            if entry and site.venue_closure_applies(v, entry):
                return entry['closed'], entry['checked'], entry['url']
        elif field == 'price_day_pass':
            claim = site.headline_publication(v, today)
            if claim and key == v['price_key']:
                column = self.projection.PublicationInputs.price_column(v['c'])
                if site.won(row[column]) == v['price']:
                    return int(row[column]), claim.checked_on.isoformat(), claim.source_url
        else:
            for label, text in v['facts']:
                if label != key:
                    continue
                for part in site.publication_clauses(label, text):
                    claim = site.resolve_publication(v, label, part, today)
                    if claim:
                        raw = '24_hours' if part == '24 hours' else part
                        value = normalize_value('hours', {'hours': raw})
                        if not value['reason']:
                            return value['normalized_value'], claim.checked_on.isoformat(), claim.source_url
        return None, None, None

    def _state(self, slug, field, key, record, en, row):
        if field == 'closures':
            # Reuse the builder's activity gate verbatim: only a closure that
            # active_closed/venue_closure_applies (and thus closure_is_active)
            # still displays is a displayed closure. Expired closures stay in
            # CLOSED_ALL but must not count as reflected.
            entry = self.site.active_closed(self.today).get(slug)
            v = self.venues[slug]
            if entry and self.site.venue_closure_applies(v, entry):
                return {'closure': entry}
            return {'closure': None}
        matches = [i for i, (label, _) in enumerate(en['facts']) if label == key]
        if len(matches) > 1 or len(en['facts']) != len(record['facts']):
            raise ValueError
        fact = [record['facts'][matches[0]], en['facts'][matches[0]]] if matches else None
        state = {'fact': fact, 'evidence': record.get('price_hours_evidence', {}).get(key)}
        if field == 'price_day_pass':
            state['amount'] = row[self.projection.PublicationInputs.price_column(record)]
        return state

    def compare(self, slug, claim, event, output, *, auth=None):
        field, norm = claim['field'], claim['normalization']
        if field not in _PUBLIC:
            output['displayability'] = 'unsupported'
            return
        if not slug or norm['reason']:
            return
        v, en = self.venues[slug], self.en[slug]
        record = v['c']
        row, = self.rows[record['csv'], v['name']]
        if (record['slug'] != slug or en.get('slug', slug) != slug or en.get('csv', record['csv']) != record['csv']
                or not self.site.is_korea_entry(row, record)):
            return
        value, qualifiers = norm['normalized_value'], norm['qualifiers']
        if field == 'closures':
            key = 'Closure' if changes.closure_state(value) == 'closure_notice' else None
        else:
            key = self.projection.regular_slot(field, qualifiers, record, en)
        if not key:
            output.update(displayability='incompatible', public_comparison='incompatible')
            return
        state = self._state(slug, field, key, record, en, row)
        slot = self.proof.slots.get((slug, field))
        if self.proof.state == 'invalid':
            # Ledger/release validation failed, so the empty slot index must
            # not be read as "no managed slot". A public value that no longer
            # matches an applied value cannot be ruled out; block the field.
            slot_valid = False
        elif slot is None:
            # A verified release (or no publication data yet) with no managed
            # slot for this field: outcome() still reports no_change/superseded.
            slot_valid = True
        else:
            slot_valid = (key == slot['key'] and state in (slot['base'], slot['applied'])
                          and set(slot['base']) == set(state) == set(slot['applied']))
        visible, checked, source = self._visible(v, field, key, row)
        compatible = field != 'price_day_pass' or self.projection.compatible_price_notes(en, key, value)
        if visible is None:
            comparison = 'not_displayed'
        elif (qualifiers.get('scope', 'unspecified') != 'unspecified'
              and not (slot and event and event['change_id'] in slot['change_ids'] and slot['applied'] == state)):
            # An unqualified public amount is not proof of a narrower scope.
            comparison = 'unknown'
        else:
            comparison = 'same' if visible == value else 'different'
        output.update(displayability='eligible' if compatible else 'incompatible',
                      public_comparison=comparison, public_checked_on=checked)
        if not slot_valid:
            output['displayability'] = 'unknown'
        elif event and compatible:
            qualifier = stable_json(qualifiers)
            verify = functools.partial(self.history.verify_change, field=field, qualifier=qualifier, auth=auth)
            same = comparison == 'same' and checked == event['checked'] and source == event['requested_url']
            output['publication_state'] = self.proof.outcome(event, slug, key, state, same,
                                                             name=v['name'], kind=record['csv'], verify=verify)


def _field_result(field, reasons):
    outcomes = set()
    state = field['publication_state']
    if state in ('reflected', 'superseded'):
        outcomes.add(state)
    elif state in ('pending', 'failed'):
        outcomes.add('publication_' + state)
    if field['public_comparison'] == 'same':
        outcomes.add('same_public_value')
    if field['prior_comparison'] == 'same':
        outcomes.add('same_prior_value')
    if field['observation_state'] == 'first':
        outcomes.add('first_observation')
    if field['change_ref'] and state == 'unknown':
        outcomes.add('publication_review_required')
    if field['displayability'] in ('incompatible', 'unsupported'):
        reasons.add('not_displayable')
    field['linked'] = bool(not reasons and field['displayability'] == 'eligible' and field['current_official'])
    if not field['linked']:
        field['publication_state'] = 'unknown'
    _result(field, reasons | outcomes if field['linked'] else reasons, extra=outcomes - {'reflected'})


def _field_order(field):
    return (field['public_field'] or field['field'], field['condition_ref'], field['approval_index'])


def _best_fields(fields):
    # Alternative URLs may support a single condition. A losing path remains
    # visible on its approval and in the overlapping reasons for the slug.
    grouped = defaultdict(list)
    for field in sorted(fields, key=_field_order):
        grouped[field['field'], field['condition_ref']].append(field)
    selected = []
    for alternatives in grouped.values():
        linked = [f for f in alternatives if f['linked']]
        if linked:
            selected.append(min(linked, key=lambda f: _OUTCOMES.index(f['primary_result'])))
        else:
            selected.extend(alternatives)
    return selected


def _finish(row, reasons, extra=()):
    fields = _best_fields(row['fields'])
    chosen = reasons | {f['primary_result'] for f in fields}
    all_reasons = set(extra).union(*(f['reasons'] for f in row['fields']))
    _result(row, chosen, extra=all_reasons)


class _Intersection:
    """Use one explicit identity graph for the two directions of the report."""

    def __init__(self, rows, mapping, twin, inventory, policy, inputs, evidence, history, display, now):
        self.rows, self.mapping, self.twin = rows, mapping, twin
        self.inputs, self.evidence, self.history, self.display = inputs, evidence, history, display
        self.approvals = policy['approvals']
        self.complete_inventory = inventory is not None and inputs['mapping'] == inputs['twin'] == 'ok'
        self.slug_keys = defaultdict(list)
        for key, slug in mapping.items():
            self.slug_keys[slug].append(key)
        self.review = None
        self.audit, self.audit_reasons, self.approved = None, [], set()
        policy_reasons, policy_blocked, policy_duplicate_urls, _ = policy_approval_reasons(self.approvals)
        self.policy_audit = {'approvals': len(self.approvals), 'blocked': sum(policy_blocked.values()),
                             'blocked_reasons': policy_blocked, 'duplicate_urls': policy_duplicate_urls}
        keys = set(mapping) | {identity(a) for a in self.approvals}
        if inventory is not None:
            claims = evidence.claims.values() if evidence else ()
            self.review = OfficialReview(inventory, claims=claims, now=now)
            self.audit, self.approved = audit_approvals(self.approvals, self.review, reasons=self.audit_reasons)
            keys.update(self.review.venues)
            keys.update(self.review.targets)
        else:
            # Active DB unavailable: keep the policy-only summary and reasons.
            self.audit_reasons = policy_reasons
            self.audit = self.policy_audit
        self.ids = Counter(vid for vid, _ in keys)
        self.duplicate_keys, self.duplicate_branches = _duplicates(keys, twin)
        self.by_key = defaultdict(list)
        self.by_approval = []
        self.failures = {}
        self._build()

    def _mapping_reasons(self, key):
        reasons = set()
        slug = self.mapping.get(key)
        target = self.review.targets.get(key) if self.review else None
        if (self.ids[key[0]] > 1 or key[1] in self.duplicate_keys
                or (target and target.get('manual_identity_ambiguous'))):
            reasons.add('identity_conflict')
        if self.twin is None and slug in self.rows:
            reasons.add('unknown')
        elif self.twin and self.twin.get(key[1]) in self.duplicate_branches:
            reasons.add('duplicate_twin_branch')
        if self.inputs['mapping'] == 'ok':
            if not slug:
                reasons.add('unmapped')
            elif slug not in self.rows:
                reasons.add('not_published')
            if slug and len(self.slug_keys[slug]) > 1:
                reasons.add('duplicate_mapping')
        else:
            reasons.add('unknown')
        return reasons

    def _approval(self, index, approval):
        key, url = identity(approval), approval['source_url']
        reasons = self._mapping_reasons(key)
        slug = self.mapping.get(key) if not reasons else None
        row = dict(approval_index=index, venue_ref=digest(key), url_ref=digest(['url', url]),
                   site_slug=slug, mapping_state=next((r for r in _BLOCKERS if r in reasons),
                                                      'mapped' if slug else 'unknown'),
                   identity_match=None, current_authorization=None, audit_reason='unknown',
                   approved_evidence_state='unknown', latest_fetch='unknown', latest_receipt='unknown',
                   direct_claims=None, claims=[], fields=[])
        auth = approved = None
        unique = False
        target = self.review.targets.get(key) if self.review else None
        if self.review:
            row['identity_match'] = key in self.review.venues and 'identity_conflict' not in reasons
        if target and approval['source_kind'] == 'web':
            auth = source_authorization(target, url)
        # Finder gaps can be the only reason a venue or URL enters the
        # inventory. An incomplete inventory proves grants, never their loss.
        if not self.complete_inventory and self.evidence and self.evidence.binding_rejected(key, url):
            # Even a surviving URL's fingerprint includes its missing siblings.
            auth = None
        if self.complete_inventory or auth:
            unique = self.review.owners.get(url) == {key} and 'identity_conflict' not in reasons
            approved = url in self.approved
            audit_reason = self.audit_reasons[index]
            row.update(current_authorization=bool(auth), audit_reason=audit_reason or 'ok')
            if not target:
                reasons.add('target_removed')
            elif not auth:
                reasons.add('url_not_authorized')
            if audit_reason == 'duplicate_source_url' or len(self.review.owners.get(url, ())) > 1:
                reasons.add('duplicate_source_url')
            elif (audit_reason == 'ownership_or_binding_unverified' and auth and not self.evidence
                  and _public(approval['registrable_domain'])):
                # Public facilities additionally require direct collector evidence.
                row['audit_reason'] = 'unknown'
                reasons.add('unknown')
            elif not approved and auth:
                reasons.add('not_approved')
        else:
            # The complete-inventory audit and backlog contain synthetic
            # retirements in this case. Keep independent rows and SQL counts.
            audit_reason = self.audit_reasons[index]
            if self.review is None:
                # Active DB unavailable: the policy-only blocker still holds.
                if audit_reason:
                    row['audit_reason'] = audit_reason
                    reasons.add(audit_reason)
                else:
                    reasons.add('unknown')
            else:
                self.audit = None
                reasons.add('unknown')
        if self.evidence:
            try:
                failures, paths = self.evidence.describe(row, approval, auth, unique, approved,
                                                         complete_inventory=self.complete_inventory)
            except _INPUT_ERRORS:
                self.inputs['receipt'] = 'invalid'
                row.update(claims=[], direct_claims=None, latest_receipt='unknown')
                failures, paths = {'unknown'}, []
            for claim, item, qualifier, blocked in paths:
                if (self.review and self.evidence.runtime_ok and claim['extraction_method'] == 'rules'
                        and item['model_state'] == 'unknown'):
                    self.inputs['reconfirmation'] = 'unknown'
                field = {name: item[name] for name in ('claim_ref', 'candidate_ref', 'condition_ref', 'field',
                                                        'model_state', 'current_official', 'conflict')}
                field.update(approval_index=index, public_field=_PUBLIC.get(item['field']),
                             displayability='unknown', public_comparison='unknown', public_checked_on=None,
                             observation_state='unknown', prior_comparison='unknown', change_ref=None,
                             publication_state='unknown')
                try:
                    event = self.history.compare(claim, qualifier, auth, field, blocked)
                except _INPUT_ERRORS:
                    self.inputs['baselines'] = 'incompatible'
                    event = None
                    blocked.add('unknown')
                if event:
                    field['change_ref'] = digest(['change', event['change_id']])
                if self.display and self.review:
                    try:
                        self.display.compare(slug, claim, event, field, auth=auth)
                    except _INPUT_ERRORS:
                        self.inputs['display'] = 'invalid'
                _field_result(field, reasons | blocked)
                row['fields'].append(field)
            reasons.update(failures)
        self.failures[index] = reasons
        row['fields'].sort(key=_field_order)
        self.by_key[key].append(row)
        return row

    def _build(self):
        slots = defaultdict(list)
        for index, approval in enumerate(self.approvals):
            row = self._approval(index, approval)
            self.by_approval.append(row)
            for field in row['fields']:
                if field['linked']:
                    slots[row['site_slug'], field['public_field']].append(field)
        for fields in slots.values():
            if len({f['condition_ref'] for f in fields}) > 1:
                for field in fields:
                    field.update(linked=False, publication_state='unknown')
                    _result(field, {'slot_conflict', 'not_displayable'})
        for row in self.by_approval:
            _finish(row, self.failures[row['approval_index']])

    def slug_row(self, slug, policy_valid):
        public, keys = self.rows[slug], self.slug_keys[slug]
        row = {name: public[name] for name in ('site_slug', 'checks', 'missing_fields', 'blocking_reason',
               'stored_coverage', 'first_evidence_review', 'current_target', 'twin_mapped', 'twin_duplicate',
               'identity_conflict', 'official_source_available')}
        if not policy_valid:
            row['official_source_available'] = None
            if row['blocking_reason'] == 'not_approved':
                row['blocking_reason'] = 'unknown'
        approvals = sorted((r for key in keys for r in self.by_key[key]), key=lambda r: r['approval_index'])
        if (approvals and not public['official_source_available']
                and any(a['audit_reason'] == 'unknown' for a in approvals)):
            row['official_source_available'] = None
            if row['blocking_reason'] in ('not_approved', 'no_official_candidate'):
                row['blocking_reason'] = 'unknown'
        row.update(approval_indices=[r['approval_index'] for r in approvals],
                   urls=[{name: r[name] for name in ('approval_index', 'url_ref', 'current_authorization',
                          'audit_reason', 'approved_evidence_state', 'latest_receipt', 'latest_fetch',
                          'primary_result')} for r in approvals],
                   fields=sorted((f for r in approvals for f in r['fields']), key=_field_order))
        if not keys:
            reasons = {'unmapped'} if self.inputs['mapping'] == 'ok' else {'unknown'}
        else:
            reasons = set().union(*(self._mapping_reasons(key) for key in keys))
        row['mapping_state'] = next((r for r in _BLOCKERS if r in reasons),
                                    'mapped' if keys and not reasons else 'unknown')
        row['venue_ref'] = digest(keys[0]) if len(keys) == 1 and not reasons else None
        if row['mapping_state'] == 'identity_conflict':
            row['identity_conflict'] = True
        if 'duplicate_twin_branch' in reasons:
            row['twin_duplicate'] = True
        if approvals:
            if not any(f['linked'] for f in row['fields']):
                reasons.update(r['primary_result'] for r in approvals)
        elif len(keys) == 1:
            if self.complete_inventory and keys[0] not in self.review.targets:
                reasons.add('target_removed')
            if policy_valid:
                reasons.add('not_approved')
        _finish(row, reasons, (reason for r in approvals for reason in r['reasons']))
        return row

    def result(self, resolution, policy, summary, now, proof):
        valid = resolution != 'invalid'
        evaluated = valid and self.review is not None and self.audit is not None
        available = evaluated and self.evidence is not None
        by_slug = [self.slug_row(slug, valid) for slug in sorted(self.rows)]
        tables = {'by_approval': self.by_approval, 'by_slug': by_slug}
        approved = len(self.approvals) if valid else None
        primary = {name: Counter(r['primary_result'] for r in rows) for name, rows in tables.items()}
        reasons = {name: Counter(code for r in rows for code in r['reasons']) for name, rows in tables.items()}
        mapped = {r['site_slug'] for r in self.by_approval if r['site_slug']}
        linked = {(r['site_slug'], f['public_field'], f['condition_ref']) for r in by_slug
                  for f in r['fields'] if f['linked']}
        reflected = {(r['site_slug'], f['public_field']) for r in by_slug for f in r['fields']
                     if f['linked'] and f['publication_state'] == 'reflected'}
        counts = dict(approval_rows=approved, published_slugs=len(by_slug),
                      distinct_urls=len({a['source_url'] for a in self.approvals}) if valid else None,
                      distinct_venues=len({identity(a) for a in self.approvals}) if valid else None,
                      current_official_urls=len(self.approved) if evaluated else None,
                      current_official_candidates=self.evidence.totals['current_official'] if available else None,
                      mapped_published_venues=None, approved_published_venues=None,
                      linked_venues=None, linked_fields=None, linked_field_scopes=None, reflected_fields=None)
        if valid and self.inputs['mapping'] == 'ok' and self.twin is not None:
            counts['mapped_published_venues'] = len(mapped)
            if evaluated:
                counts['approved_published_venues'] = summary['stored_coverage']['approved_venues']
            if available:
                counts.update(linked_venues=len({k[0] for k in linked}), linked_fields=len({k[:2] for k in linked}),
                              linked_field_scopes=len(linked), reflected_fields=len(reflected))
        for name in ('approval_sql_rows', 'matched_receipt_rows', 'matched_claim_rows'):
            counts[name] = self.evidence.counts[name] if valid and self.evidence else None
        partial = (resolution in ('absent', 'invalid') or not self.audit or self.audit['blocked']
                   or any(state != 'ok' for name, state in self.inputs.items()
                          if not (name == 'publication' and state == 'unknown')))
        evidence = self.evidence if available else None
        publication = {'remote': 'unknown'}
        if proof.ready is not None:
            publication['ready'] = proof.ready
        if proof.pending != 'unknown':
            publication['pending_release'] = proof.pending
        return dict(schema_version=1, state='partial' if partial else 'ok', as_of=now.isoformat(),
                    snapshot_consistency='unknown', inputs=self.inputs, counts=counts, **tables,
                    policy=dict(resolution=resolution, approval_rows=approved, fingerprint=policy['fingerprint']),
                    audit=self.audit if valid else None, publication=publication,
                    approved_evidence=evidence.queues['approved_evidence'] if evidence else None,
                    totals=evidence.totals if evidence else None,
                    rules_backlog=(evidence.queues['rules_backlog']
                                   if evidence and evidence.runtime_ok and self.complete_inventory else None),
                    primary_counts=primary, reason_counts=reasons)


@offline_diagnostics()
def explain_report(settings, now, *, dist=None):
    """Keep the public denominator even when a private input cannot be evaluated."""
    from . import policy_audit

    now = now.astimezone(KST)
    today = now.date()
    venues, inputs = {}, {}
    rows = _published(today, details=venues)
    try:
        resolution, policy = resolve_policy(settings, today=today)
    except _INPUT_ERRORS:
        resolution, policy = 'invalid', None
    policy = policy or load_policy()  # Explicit deny-all prevents any implicit re-read.
    try:
        mapping = _mapping(settings.data_dir)
        inputs['mapping'] = 'ok' if (settings.data_dir / 'site_slug_map.json').exists() else 'missing'
    except _INPUT_ERRORS:
        mapping, inputs['mapping'] = {}, 'invalid'
    try:
        twin = _twin(settings, strict=True)
        inputs['twin'] = 'ok' if twin is not None else 'missing'
    except _INPUT_ERRORS as exc:
        twin, inputs['twin'] = None, policy_audit.database_error(exc)
    projection = _projection()
    baselines = evidence = None
    history = _History(now)
    with ExitStack() as stack:
        retries = stack.enter_context(policy_audit.retry_snapshot(settings, inputs=inputs, now=now))
        try:
            db = stack.enter_context(policy_audit.collector_snapshot(settings))
            inputs['collector'] = 'missing' if db is None else 'ok'
            if db is not None:
                evidence = policy_audit.ApprovalEvidence(db, retries, policy, now,
                                                         runtime_ok=inputs['runtime'] == 'ok')
        except _INPUT_ERRORS as exc:
            inputs['collector'] = policy_audit.database_error(exc)
        snapshot = _InventoryInputs(mapping, rows, twin, tuple(evidence.saved.values()) if evidence else ())
        token = _inventory_inputs.set(snapshot)
        try:
            inventory = current_inventory(settings, now=now, bounded=True, resolved=policy)
            inputs['inventory'] = 'ok'
        except _INPUT_ERRORS:
            inventory = None
            inputs['inventory'] = 'inventory_unavailable'
        finally:
            _inventory_inputs.reset(token)
        if evidence and inventory:
            try:
                evidence.reconcile(db, retries, inventory, policy)
            except _INPUT_ERRORS as exc:
                evidence = None
                inputs['collector'] = policy_audit.database_error(exc)
        if evidence:
            if evidence.invalid_confirmations or (inventory and evidence.runtime_ok
                                                  and evidence.queues['rules_backlog'] is None):
                inputs['reconfirmation'] = 'unknown'
            try:
                baselines = history.read_baselines(db)
                if baselines is None:
                    inputs['baselines'] = 'incompatible'
                elif baselines[2]:
                    inputs['baselines'] = 'rebaseline_required'
                else:
                    history.load(db, projection, evidence.saved.values(), inventory)
            except _INPUT_ERRORS:
                inputs['baselines'] = 'incompatible'
    root = Path(os.environ.get('HANSET_DATA_DIR') or DATA)
    proof = ops_health.PublicationProof(root, _builder(), now, history.events)
    inputs['publication'] = proof.state
    try:
        display = _Display(venues, today, projection, proof, history)
    except _INPUT_ERRORS:
        inputs['display'], display = 'invalid', None
    sources = defaultdict(list)
    for key, slug in mapping.items():
        sources[slug].append(key)
    candidates, approved, status = {}, {}, 'unknown'
    if inventory:
        mapped = {key for key, slug in mapping.items() if slug in rows}
        candidates, approved, status = _sources(settings, inventory, mapped, today, resolved=policy, now=now,
                                                claims=evidence.saved.values() if evidence else ())
        if resolution in ('absent', 'invalid'):
            status = resolution
    result = _report(settings, inventory, today, dist, rows, sources, inputs['mapping'] == 'ok',
                     candidates, approved, status, twin, baselines, inputs=inputs, evidence=evidence)
    links = _Intersection(rows, mapping, twin, inventory, policy, inputs, evidence, history, display, now)
    result['explain'] = links.result(resolution, policy, result['summary'], now, proof)
    return result
