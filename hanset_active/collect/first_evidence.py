"""Read-only first-evidence review proposals. Never write, send, or publish.

A first official observation of a not-yet-published field produces no change
event. This module turns the field-level signal from the `gaps` coverage
diagnostic (`first_evidence_review`) into a value-, condition-, evidence- and
page-scoped review proposal for the operator.

Nothing here writes the site, the collector DB, the Outbox or deployment
metrics. `records()` is pure and read-only; `write_review()` only records a
private, idempotent review artifact when the operator explicitly asks for it.
"""
from collections import Counter, defaultdict
from contextlib import ExitStack
from datetime import datetime
import json

from hanset_active.util.timeutil import KST, kst_now

from . import changes, policy_audit
from .change_feeds import _mapping
from .config import DEFAULT_MODEL, CollectSettings
from .ground import offline_diagnostics
from .normalize import normalize_value
from .plan import digest, identity
from .promotion_ops import current_inventory
from .private_io import read_json
from .promotion_policy import load_policy, resolve_policy
from .published_gaps import (
    _INPUT_ERRORS, _Display, _InventoryInputs, _baseline_rows, _builder, _duplicates,
    _inventory_inputs, _projection, _published, _sources, _twin,
)
from .state import atomic_json
from .targets import source_authorization

SCHEMA_VERSION = 1
ARTIFACT_NAME = 'first-evidence-review.json'
_ID_TAG = 'first_evidence_review_v1'
# The public field a collector field may fill. closures and the other
# operation-review channels (sunday/access/booking/tattoo/images) never enter.
_PUBLIC_FIELD = {'price_day_pass': 'price', 'hours': 'hours'}
_GENERAL_SCOPE = frozenset({'unspecified', 'regular', 'general', 'venue', 'public'})


def register(modes):
    command = modes.add_parser(
        'first-evidence',
        help='Propose first official observations as a read-only review, without writing')
    command.add_argument('--json', action='store_true', help='Compact JSON')
    command.add_argument('--out', action='store_true',
                         help='Write the private review artifact (idempotent, --out only)')


def dispatch(args):
    try:
        settings = CollectSettings(active_dir=args.data_dir, model=DEFAULT_MODEL)
        now = kst_now()
        proposals, counts, inputs = records(settings, now)
        result = {
            'state': _result_state(inputs),
            'as_of': now.astimezone(KST).date().isoformat(),
            'counts': dict(counts),
            'inputs': inputs,
            # stdout is de-identified: only site_slug/stable_id/status/reason
            # leave it. `reason` may carry a bounded, safe_text-vetted condition
            # token (a qualifier name or an enum scope/ticket value, e.g.
            # `scope=weekday`), never a URL, fact value, venue key or venue name.
            # The full record (URL, value, conditions, affected pages) exists
            # only in the private --out artifact.
            'proposals': [{name: p[name] for name in ('site_slug', 'stable_id', 'status', 'reason')}
                          for p in proposals],
            'auto_publish_to_site': False,
            'rights': 'internal_review_only',
        }
        if args.out:
            write_review(settings, proposals, result['as_of'])
    except _INPUT_ERRORS:
        result = {'state': 'error', 'reason': 'diagnostic_input_unavailable'}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=None if args.json else 2))
    return 0 if result['state'] in ('ok', 'partial') else 2


def _result_state(inputs):
    if inputs.get('policy') in ('absent', 'invalid'):
        return 'partial'
    if any(state != 'ok' for name, state in inputs.items() if name != 'policy'):
        return 'partial'
    return 'ok'


@offline_diagnostics()
def records(settings, now=None):
    """Return (proposals, counts, inputs). Pure and read-only over local stores."""
    now = (now or kst_now()).astimezone(KST)
    today = now.date()
    venues, inputs = {}, {}
    rows = _published(today, details=venues)
    try:
        resolution, policy = resolve_policy(settings, today=today)
    except _INPUT_ERRORS:
        resolution, policy = 'invalid', None
    policy = policy or load_policy()
    inputs['policy'] = resolution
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
    reason_map = {}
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
        if db is not None:
            try:
                reason_map = changes.review_holds(db)
                holds = changes.source_conflicts(db) | set(reason_map)
                baselines = _baseline_rows(db, holds=holds)
                if baselines is None:
                    inputs['baselines'] = 'incompatible'
                elif baselines[2]:
                    inputs['baselines'] = 'rebaseline_required'
            except _INPUT_ERRORS:
                inputs['baselines'] = 'incompatible'
    try:
        display = _Display(venues, today, projection, None, None)
    except _INPUT_ERRORS:
        inputs['display'], display = 'invalid', None
    approved = {}
    if inventory:
        mapped = {key for key, slug in mapping.items() if slug in rows}
        _, approved, _ = _sources(settings, inventory, mapped, today, resolved=policy, now=now,
                                  claims=evidence.saved.values() if evidence else ())

    proposals = []
    counts = Counter()
    if (inventory and baselines is not None and display is not None and twin is not None
            and inputs['mapping'] == 'ok' and not baselines[2]):
        all_rows, holds, needs_rebaseline = baselines
        targets = {identity(t): t for t in inventory['authorization']}
        by_id = dict(identity(v) for v in inventory['recorded_venues'])
        slug_keys = defaultdict(list)
        for key, slug in mapping.items():
            slug_keys[slug].append(key)
        identities = {key for keys in slug_keys.values() for key in keys}
        duplicate_keys, duplicate_branches = _duplicates(identities, twin)
        site = display.site
        en = display.en
        conflict_scopes = set()
        for slug in sorted(rows):
            keys = slug_keys.get(slug, ())
            key = keys[0] if len(keys) == 1 else None
            if len(keys) != 1:
                proposals.append(_review_record(key, slug, 'duplicate_mapping' if keys else 'unmapped'))
                continue
            identity_conflict = key[1] in duplicate_keys or by_id.get(key[0], key[1]) != key[1]
            if identity_conflict:
                proposals.append(_review_record(key, slug, 'identity_conflict'))
                continue
            branch = twin.get(key[1])
            if branch is not None and branch in duplicate_branches:
                proposals.append(_review_record(key, slug, 'duplicate_twin_branch'))
                continue
            target = targets.get(key)
            if target is None:
                proposals.append(_review_record(key, slug, 'not_targeted'))
                continue
            for entry in all_rows.get(key, ()):
                if entry['state'] != 'active':
                    continue
                public = _PUBLIC_FIELD.get(entry['field'])
                if public is None:
                    continue
                url = entry['source_identity']
                auth = source_authorization(target, url, entry['final_url'])
                if not auth or auth['target_fingerprint'] != entry['target_fingerprint'] or needs_rebaseline:
                    continue
                if (entry['last_event_id'] or entry['processed'] != 1 or entry['final_url'] != url
                        or entry['newer']):
                    continue
                if url not in approved.get(key, ()):
                    continue
                at = datetime.fromisoformat(entry['observed_at'])
                # Naive observed_at is skipped, not crashed on — matching the
                # gaps `_coverage` first-evidence gate (published_gaps.py:265-293).
                if at.tzinfo is None or not (0 <= (today - at.astimezone(KST).date()).days <= 90):
                    continue
                scope = (*key, entry['field'], entry['qualifier_key'])
                checked_on = at.astimezone(KST).date().isoformat()
                if scope in holds:
                    # Conflict path: one conflicting condition is one review
                    # item, whatever the number of disagreeing sources or
                    # values. Held evidence never contributes a value:
                    # value_json='', conditions are emitted best-effort ({} when
                    # the qualifier dict is malformed or unsafe) — unsafe
                    # evidence is dropped from the value, never skipped silently.
                    if scope in conflict_scopes:
                        continue
                    conflict_scopes.add(scope)
                    reason = reason_map.get(scope, 'source_conflict')
                    proposals.append(_value_record(
                        key, slug, public, entry['field'], entry['qualifier_key'], '',
                        _safe_qualifiers(entry['qualifier_key']) or {}, status='conflict', reason=reason,
                        url=url, checked_on=checked_on))
                    continue
                # Non-conflict path: a qualifier that is not a dict, or any
                # string value failing safe_text, is skipped — unsafe evidence
                # never enters a proposal.
                qualifiers = _safe_qualifiers(entry['qualifier_key'])
                if qualifiers is None:
                    continue
                value = json.loads(entry['value_json'])
                raw = {**qualifiers, 'hours' if entry['field'] == 'hours' else 'amount': value}
                norm = normalize_value(entry['field'], raw)
                if (norm['reason'] or norm['qualifiers'] != qualifiers
                        or norm['comparison_key'] != entry['comparison_key']):
                    continue
                record = venues[slug]['c']
                en_record = en[slug]
                key_slot = projection.regular_slot(entry['field'], qualifiers, record, en_record)
                if key_slot is None:
                    proposals.append(_value_record(
                        key, slug, public, entry['field'], entry['qualifier_key'], entry['value_json'],
                        qualifiers, status='unsupported_scope',
                        reason=_scope_reason(entry['field'], qualifiers), url=url, checked_on=checked_on))
                    continue
                if entry['field'] == 'price_day_pass' and not projection.compatible_price_notes(
                        en_record, key_slot, value):
                    proposals.append(_value_record(
                        key, slug, public, entry['field'], entry['qualifier_key'], entry['value_json'],
                        qualifiers, status='unsupported_scope', reason='price_notes',
                        url=url, checked_on=checked_on))
                    continue
                canonical, _, _ = _slot_before(display, slug, entry['field'], key_slot)
                before = _render(site, entry['field'], key_slot, canonical) if canonical is not None else None
                after = _render(site, entry['field'], key_slot, value)
                if canonical is None:
                    status = 'first_fill'
                elif canonical == value:
                    status = 'same_value'
                else:
                    status = 'changed'
                proposals.append(_value_record(
                    key, slug, public, entry['field'], entry['qualifier_key'], entry['value_json'],
                    qualifiers, status=status, before=before, after=after, url=url, checked_on=checked_on))
    # Co-supporting sources of the same value share one stable_id and one item.
    deduped = {}
    for proposal in proposals:
        deduped.setdefault(proposal['stable_id'], proposal)
    proposals = sorted(deduped.values(), key=lambda p: (p['site_slug'] or '', p['stable_id']))
    counts = Counter(p['status'] for p in proposals)
    return proposals, counts, inputs


def _safe_qualifiers(qualifier_key):
    try:
        conditions = json.loads(qualifier_key)
    except (ValueError, TypeError):
        return None
    if not isinstance(conditions, dict):
        return None
    if not all(changes.safe_text(v) for v in conditions.values() if isinstance(v, str)):
        return None
    return conditions


def _scope_reason(field, qualifiers):
    scope = qualifiers.get('scope', 'unspecified')
    if scope not in _GENERAL_SCOPE:
        return f'scope={scope}'
    if field == 'price_day_pass':
        extra = set(qualifiers) - {'scope', 'ticket'}
        if extra:
            return sorted(extra)[0]
        ticket = qualifiers.get('ticket')
        if ticket not in (None, 'day_pass'):
            return f'ticket={ticket}'
    else:
        extra = set(qualifiers) - {'scope'}
        if extra:
            return sorted(extra)[0]
    return 'scope'


def _slot_before(display, slug, field, key):
    """Current displayed canonical value, straight from the raw templates."""
    v = display.venues[slug]
    record = v['c']
    row, = display.rows[record['csv'], v['name']]
    return display._visible(v, field, key, row)


def _render(site, field, key, canonical):
    if field == 'price_day_pass':
        value = site.won(str(canonical))
        return {'en': {'label': key, 'value': value}, 'ko': {'label': '요금', 'value': value}}
    value = '24 hours' if canonical == '24_hours' else canonical.replace('-', '–')
    return {'en': {'label': 'Hours', 'value': value}, 'ko': {'label': '운영시간', 'value': value}}


def _affected(slug):
    return [f'/finder/{slug}/', f'/ko/finder/{slug}/', '/finder/', '/ko/finder/']


def _venue_ref(key, slug):
    return digest(['venue', key[0], key[1]]) if key else digest(['slug', slug])


def _review_record(key, slug, reason):
    venue_ref = _venue_ref(key, slug)
    return {
        'stable_id': digest([_ID_TAG, venue_ref, 'new_venue_review', reason]),
        'venue_ref': venue_ref,
        'site_slug': None,
        'field': None,
        'collector_field': None,
        'status': 'new_venue_review',
        'reason': reason,
        'conditions': {},
        'before': None,
        'after': None,
        'affected_pages': [],
        'evidence': None,
        'rights': 'internal_review_only',
        'auto_publish_to_site': False,
    }


def _value_record(key, slug, public_field, collector_field, qualifier_key, value_json, conditions, *,
                  status, reason=None, before=None, after=None, url=None, checked_on=None):
    venue_ref = digest(['venue', key[0], key[1]])
    return {
        'stable_id': digest([_ID_TAG, venue_ref, collector_field, qualifier_key, value_json,
                             changes.NORMALIZER_VERSION]),
        'venue_ref': venue_ref,
        'site_slug': slug,
        'field': public_field,
        'collector_field': collector_field,
        'status': status,
        'reason': reason,
        'conditions': conditions,
        'before': before,
        'after': after,
        'affected_pages': _affected(slug),
        'evidence': {'source_url': url, 'checked_on': checked_on} if url and checked_on else None,
        'rights': 'internal_review_only',
        'auto_publish_to_site': False,
    }


def write_review(settings, proposals, day):
    """Merge today's proposals into a private artifact by stable_id (idempotent)."""
    path = settings.data_dir / ARTIFACT_NAME
    prior = []
    try:
        saved = read_json(path)
        if (isinstance(saved, dict) and saved.get('schema_version') == SCHEMA_VERSION
                and saved.get('day') == day and saved.get('auto_publish_to_site') is False
                and isinstance(saved.get('proposals'), list)):
            prior = [p for p in saved['proposals'] if isinstance(p, dict) and p.get('stable_id')]
    except (OSError, ValueError, TypeError):
        pass
    combined = {p['stable_id']: p for p in prior}
    combined.update({p['stable_id']: p for p in proposals})
    artifact = {'schema_version': SCHEMA_VERSION, 'day': day,
                'proposals': sorted(combined.values(), key=lambda p: p['stable_id']),
                'auto_publish_to_site': False}
    atomic_json(path, artifact)
