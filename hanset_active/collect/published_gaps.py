"""Read-only public coverage, identity and change-detection diagnostics.

The site builder is the authority on what Finder can display. In particular,
a CSV number is not a public price and a generic schedule is not Sunday proof.
No URL, evidence, private identifier or candidate value belongs in this report.
"""
from collections import Counter, defaultdict
from datetime import datetime, time
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sqlite3
import sys

from hanset_active.config import REPO_ROOT
from hanset_active.util.timeutil import KST, kst_now
from hanset_active.util.urls import is_excluded
from . import CollectError, changes, target_inventory
from .change_feeds import _mapping
from .config import DEFAULT_MODEL, CollectSettings
from .diagnostic_db import ledger
from .plan import identity
from .private_io import read
from .promotion_ops import current_inventory
from .promotion_policy import configured_policy
from .safety import evidence_rejection
from .stored_coverage import inspect_saved
from .targets import source_authorization


def register(modes):
    gaps = modes.add_parser('gaps', help='Audit published Finder coverage without fetching or writing')
    gaps.add_argument('--published', action='store_true', required=True)
    gaps.add_argument('--dist', type=Path, help='Also compare against the Finder cards of a local release')
    inventory = modes.add_parser('inventory', help='Snapshot full authorization counts and anonymized target IDs')
    inventory.add_argument('--previous', type=Path, help='Prior inventory JSON for a target-by-target comparison')
    for command in (gaps, inventory):
        command.add_argument('--json', action='store_true', help='Compact JSON')


def dispatch(args):
    try:
        settings = CollectSettings(active_dir=args.data_dir, model=DEFAULT_MODEL)
        now = kst_now()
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
    except (CollectError, OSError, sqlite3.Error, ValueError, TypeError, AttributeError,
            KeyError, RecursionError, SystemExit):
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


def _published(today, *, core_only=False):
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


def _twin(settings):
    with ledger(settings.twin_dir / 'twin.sqlite3') as db:
        if db is None:
            return None
        return dict(db.execute("""SELECT substr(c.subject_ref,8),e.entity_id
            FROM candidate_branches c LEFT JOIN entities e
            ON e.entity_id=c.branch_id AND e.entity_type='branch'
            WHERE c.subject_ref LIKE 'active:%'"""))


def _duplicates(identities, twin):
    keys = Counter(key for _, key in identities)
    branches = Counter(twin.get(key) for _, key in identities) if twin else {}
    return ({key for key, count in keys.items() if count > 1},
            {branch for branch, count in branches.items() if branch and count > 1})


def _sources(settings, inventory, mapped, today, *, resolved=None, now=None):
    from .official_review import OfficialReview, public_evidence
    from .official_review import audit_approvals
    focus = [t for t in inventory['authorization'] if identity(t) in mapped]
    # Inspect all owners for collisions but only the mapped targets for coverage.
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
        if not changes.has_schema(db):
            return None
        rows = defaultdict(list)
        for r in db.execute("""SELECT b.venue_id,b.venue_key,b.field,b.qualifier_key,b.source_identity,
                b.target_fingerprint,b.state,b.last_event_id,b.observed_at,o.final_url,o.processed,
                EXISTS (SELECT 1 FROM web_change_observations newer
                        WHERE newer.venue_id=b.venue_id AND newer.venue_key=b.venue_key
                        AND newer.source_identity=b.source_identity AND newer.observed_seq>b.observed_seq) AS newer
                FROM web_change_baselines b LEFT JOIN web_change_observations o
                  ON b.source_observation_id=o.observation_id AND b.venue_id=o.venue_id AND b.venue_key=o.venue_key
                  AND b.source_identity=o.requested_url AND b.target_fingerprint=o.target_fingerprint"""):
            if r['field'] in changes.FIELDS:
                rows[identity(r)].append(r)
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
    targets, candidates, approved = {}, {}, {}
    policy_status = 'unknown'
    identities = {key for slug, keys in mapping.items() if slug in rows for key in keys}
    by_id = {}
    if inventory is not None:
        targets = {identity(t): t for t in inventory['authorization']}
        by_id = dict(identity(v) for v in inventory['recorded_venues'])
        candidates, approved, policy_status = _sources(settings, inventory, identities, today)
    twin, baselines = _twin(settings), _baselines(settings)
    duplicate_keys, duplicate_branches = _duplicates(identities, twin)
    reviewable = {}
    for slug, row in rows.items():
        keys = mapping.get(slug, ())
        key = keys[0] if len(keys) == 1 else None
        target = targets.get(key)
        branch = twin.get(key[1]) if twin is not None and key else None
        identity_conflict = bool(key and (key[1] in duplicate_keys or by_id.get(key[0], key[1]) != key[1]))
        row.update(
            venue_identity_mapped=bool(key) if has_mapping else None,
            identity_conflict=identity_conflict,
            twin_mapped=bool(branch) if twin is not None and key else None,
            twin_duplicate=branch in duplicate_branches,
            current_target=bool(target) if inventory is not None and key else None,
            collector_official_urls=bool(target and target['official_urls']) if inventory is not None and key else None,
            urls_for_review=candidates.get(key, 0) if inventory is not None and key else None,
            official_source_available=bool(approved.get(key)) if inventory is not None and key else None,
        )
        ambiguous = identity_conflict or row['twin_duplicate']
        missing = sum(not row[field + '_verified'] for field in ('price', 'sunday'))
        row['collection_priority'] = 2 - missing if missing and not ambiguous and approved.get(key) else None
        if not ambiguous and approved.get(key):
            reviewable[key] = row
        _coverage(row, key, target, () if ambiguous else approved.get(key, ()), baselines, today)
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
        elif not target:
            reason, action = 'not_targeted', 'review_authorization'
        elif not row['urls_for_review']:
            reason, action = 'no_official_candidate', 'verify_ownership'
        elif not row['official_source_available']:
            reason, action = 'not_approved', 'review_source'
        elif row['first_evidence_review']:
            reason, action = None, 'review_first_evidence'
        elif row['csv_price_present'] and not row['price_verified'] and row['sunday_verified']:
            reason, action = 'price_not_publishable', 'review_price_evidence'
        elif row['sunday_conflict']:
            reason, action = 'sunday_conflict', 'review_sunday'
        else:
            reason, action = None, 'recheck_official' if _priority(row) < 5 else 'monitor'
        row.update(priority=_priority(row), blocking_reason=reason, recommended_action=action)
    saved = inspect_saved(settings, {k: approved[k] for k in reviewable}, targets,
                          min(kst_now(), datetime.combine(today, time.max, KST)))
    for row in rows.values():
        row['stored_coverage'] = None
    for key, coverage in saved.items():
        reviewable[key]['stored_coverage'] = coverage
    ordered = sorted(rows.values(), key=lambda r: (r['priority'], -len(r['missing_fields']), r['site_slug']))
    summary = {
        'stored_coverage': {
            'state': 'held' if not reviewable else 'ok' if saved else 'unavailable',
            'approved_venues': len(reviewable),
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
        'twin_duplicate_venues': sum(r['twin_duplicate'] for r in ordered),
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
        summary['finder_html'] = _compare_html(rows, dist)
    return {'state': 'ok', 'as_of': today.isoformat(), 'summary': summary, 'venues': ordered,
            'sources': {'mapping': has_mapping, 'inventory': inventory is not None, 'policy': policy_status,
                        'twin': twin is not None, 'baselines': baselines is not None},
            'official_priority': [r['site_slug'] for r in ordered if r['recommended_action'] == 'recheck_official'],
            'rights': 'internal_review_only', 'auto_publish_to_site': False}
