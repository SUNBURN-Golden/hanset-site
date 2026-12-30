"""Deterministic internal assessment. Agreement grants no publication authority."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from itertools import combinations

from hanset_active.db import deterministic_id
from hanset_active.util.timeutil import KST

from .ground import FIELDS
from .revocations import veto
from .independence import Independence
from .normalize import AVAILABILITY_FIELDS, LEGACY_VERSION, VERSION, normalize_value, stable_json
from .plan import identity
from .promotion_policy import approval_for
from .safety import evidence_rejection
from .store import validated_authorization
from .targets import canonical_requested_url, source_authorization

_PROVENANCE = {'web': ('web_verbatim', 'page_span', 1),
               'instagram': ('operator_summary', 'summary_span', 0)}


def revalidate_bindings(claims, authorization, *, testing=False):
    """Apply the current target authorization to assessment copies of claims."""
    targets, owners = defaultdict(list), defaultdict(set)
    for target in authorization:
        venue = identity(target)
        targets[venue].append(target)
        for url in target['official_urls']:
            owners[canonical_requested_url(url, testing=testing)].add(venue)
    for claim in claims:
        binding = claim['source_authorization']
        if binding is None:
            continue
        venue = identity(claim)
        matches = targets[venue]
        requested = claim.get('requested_url')
        if requested is None:
            requested = claim['source_url']
        final = claim.get('final_url')
        try:
            source_url = canonical_requested_url(claim['source_url'], testing=testing)
        except (ValueError, TypeError):
            source_url = None
        if (claim.get('outside_default') or len(matches) != 1 or matches[0].get('manual_identity_ambiguous')
                or owners.get(source_url) != {venue}
                or not isinstance(binding, dict) or source_url != binding.get('requested_url')
                or claim['source_kind'] != 'web' or not final
                or source_authorization(matches[0], requested, final, testing=testing) != binding):
            claim['binding_current'] = 0


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def _checked_at(claim):
    dates = (timestamp(claim.get(key)) for key in ('seen_at', 'confirmed_at'))
    return max((date for date in dates if date is not None), default=None)


def _identity(claim):
    return all(isinstance(claim.get(key), str) and claim[key].strip() and
               claim[key].casefold() not in ('unknown', 'unresolved', '확인 중')
               for key in ('venue_id', 'venue_key'))


def _eligibility(claim, policy, *, automatic=False):
    reasons = []
    if claim.get('superseded'):
        reasons.append('superseded_evidence')
    if claim.get('model_confirmed') is False:
        reasons.append('model_confirmation_required')
    if claim.get('status') != 'source_claim' or claim.get('rights') != 'internal_review_only':
        reasons.append('claim_not_internal_source')
    if not _identity(claim):
        reasons.append('unresolved_venue')
    provenance = tuple(claim.get(key) for key in ('evidence_origin', 'evidence_role', 'verbatim_source'))
    if any(item is None for item in provenance):
        reasons.append('legacy_provenance_unrecorded')
    elif provenance != _PROVENANCE.get(claim.get('source_kind')):
        reasons.append('provenance_invalid')
    approval, reason = approval_for(claim, policy)
    if reason and not (automatic and reason == 'source_not_approved' and claim.get('source_kind') == 'web'):
        reasons.append(reason)
    if (claim.get('binding_current') == 0 or claim.get('policy_revoked')) and 'invalid_source_url' not in reasons:
        reasons.append('source_binding_changed')
    if evidence_rejection(claim.get('quote', '') + '\n' + stable_json(claim['value'])):
        reasons.append('unsafe_evidence')
    if claim['normalization']['reason']:
        reasons.append(claim['normalization']['reason'])
    return approval, reasons


def _official(claim):
    approval = claim['approval']
    if (not approval or approval['source_kind'] != 'web' or approval.get('review_only')
            or claim.get('source_type') != 'own_site' or claim.get('binding_current') != 1
            or claim.get('outside_default')):
        return False
    return validated_authorization(claim['source_url'], claim.get('final_url'), claim.get('source_authorization'),
                                   {approval['registrable_domain']}) is not None


def _group_key(item):
    return (item['venue_id'], item['venue_key'], item['field'], stable_json(item['normalization']['qualifiers']))


def _assessment_evidence(value):
    """Time-dependent display labels never advance persistence timestamps."""
    if isinstance(value, dict):
        return {key: _assessment_evidence(item) for key, item in value.items() if key != 'freshness'}
    if isinstance(value, list):
        return [_assessment_evidence(item) for item in value]
    return value


DIAGNOSTIC_FIELDS = FIELDS | {'other'}
FIELD_COUNTS = {'claims_assessed', 'claims_eligible', 'qualifier_groups_assessed', 'conflict_groups',
                'value_groups_assessed', 'value_groups_without_candidate', 'value_groups_without_official_source',
                'pairs_assessed', 'independent_pairs', 'pairs_rejected'}
VOLUME_REASONS = {'no_eligible_claims', 'one_eligible_claim'}
FIELD_REASONS = {
    'claim_exclusions': {
        'superseded_evidence', 'model_confirmation_required', 'claim_not_internal_source',
        'unresolved_venue', 'venue_approval_mismatch', 'legacy_provenance_unrecorded', 'provenance_invalid',
        'source_not_approved', 'source_binding_changed', 'ambiguous_source_approval',
        'source_approval_identity_mismatch', 'invalid_source_url', 'source_domain_unreviewed',
        'source_origin_ambiguous', 'unsafe_evidence', 'unsupported_or_ambiguous_value', 'ambiguous_midnight_range',
    },
    'value_group_reasons': VOLUME_REASONS,
    'value_group_rejections': VOLUME_REASONS | {'no_independent_pair'},
    'pair_vetoes': {'no_web_source', 'shared_endpoint', 'shared_owner', 'shared_document_origin',
                    'overlapping_domain', 'same_content_hash'},
}


def diagnostic_field(field):
    return field if field in FIELDS else 'other'


def empty_diagnostics():
    return {field: {**dict.fromkeys(sorted(FIELD_COUNTS), 0), **{key: Counter() for key in FIELD_REASONS}}
            for field in sorted(DIAGNOSTIC_FIELDS)}


def assess(claims, existing, policy, *, now, authorization=None, venues=(), testing=False,
           include_diagnostics=False, review_directories=(), review_complete=True, review_authorization=None):
    """Reassess stored candidates even when approvals are absent or revoked.

    Current normalizable claims participate in disagreements, including legacy
    and same-page observations. Historical claims remain diagnostic evidence.
    """
    evaluated, groups = [], defaultdict(list)
    reasons = Counter()
    if include_diagnostics:
        by_field = empty_diagnostics()
    automatic = authorization is not None
    if automatic or review_authorization is not None:
        current = authorization if automatic else review_authorization
        if not review_directories:
            review_directories = next((t['directory_domains'] for t in current if t.get('directory_domains')), ())
        claims = [dict(claim) for claim in claims]
        revalidate_bindings(claims, current, testing=testing)
    # Scheduled facts-only observations have no retained text. Use the same
    # current approval and direct-evidence checks as the scheduled gap scan.
    from .official_review import OfficialReview, audit_approvals, direct_evidence
    reviewed = set()
    if automatic and policy['approvals'] and any(not c.get('quote') for c in claims):
        review = OfficialReview({'authorization': authorization, 'recorded_venues': venues,
                                 'directory_domains': review_directories},
                                claims=claims, now=now)
        _, reviewed = audit_approvals(policy['approvals'], review)

    def official(item):
        if not review_complete or not _official(item):
            return False
        if automatic and not item.get('quote'):
            return item['requested_url'] in reviewed and direct_evidence(item, now)
        return True

    independence = Independence(policy, targets=authorization or review_authorization or (), venues=venues, testing=testing)
    for raw in sorted(claims, key=lambda item: item['claim_id']):
        item = dict(raw)
        if veto(item, review_directories):
            item['policy_revoked'] = True
            item['binding_current'] = 0
        item['normalization'] = normalize_value(item['field'], item['value'])
        approval, errors = _eligibility(item, policy, automatic=automatic)
        if not errors:
            relationships, reason = independence.describe(item, approval)
            if reason:
                errors.append(reason)
            else:
                item['source_relationships'] = relationships
        item['promotion_eligible'] = not errors
        item['eligibility_reasons'] = errors
        item['approval'] = approval
        item['verification_label'] = '미확인'
        checked_at = _checked_at(item)
        item['date_basis'] = 'seen_at'
        item['checked'] = checked_at.astimezone(KST).date().isoformat() if checked_at else None
        item['freshness'] = ('오래됨' if now - checked_at > timedelta(days=90) else 'fresh') if checked_at else 'unranked'
        reasons.update(errors)
        if include_diagnostics:
            counts = by_field[diagnostic_field(item['field'])]
            counts['claims_assessed'] += 1
            counts['claims_eligible'] += int(item['promotion_eligible'])
            counts['claim_exclusions'].update(errors)
        evaluated.append(item)
        if not item['normalization']['reason'] and not item.get('superseded') and not item.get('policy_revoked'):
            groups[_group_key(item)].append(item)

    conflicts, conflicting_keys = [], set()
    proposed = {}
    for group_key, items in sorted(groups.items()):
        by_value = defaultdict(list)
        for item in items:
            by_value[item['normalization']['comparison_key']].append(item)
        is_conflict = len(by_value) > 1
        if include_diagnostics:
            counts = by_field[diagnostic_field(group_key[2])]
            counts['qualifier_groups_assessed'] += 1
            counts['conflict_groups'] += int(is_conflict)
        conflict_id = deterministic_id('collector-conflict', VERSION, group_key)
        if is_conflict:
            conflicting_keys.add(group_key)
            observed_times = [timestamp(item.get('seen_at')) for item in items]
            newest = max((seen for seen in observed_times if seen is not None), default=None)
            observations = []
            for item, seen in zip(items, observed_times):
                observations.append({key: value for key, value in item.items()
                                     if key not in ('approval', 'source_relationships')} |
                                    {'is_newest': seen is not None and seen == newest})
            conflicts.append({'conflict_id': conflict_id, 'venue_id': group_key[0],
                              'venue_key': group_key[1], 'field': group_key[2],
                              'qualifiers': items[0]['normalization']['qualifiers'],
                              'scopes': [items[0]['normalization']['qualifiers'].get('scope', 'unspecified')],
                              'state': '확인 필요', 'date_basis': 'seen_at',
                              'newest_meaning': 'most recently observed',
                              'claim_ids': [item['claim_id'] for item in items],
                              'values': [item['value'] for item in items],
                              'observations': observations,
                              'newest_claim_ids': [item['claim_id'] for item in observations if item['is_newest']]})
        for value_key, supporting in sorted(by_value.items()):
            eligible = [item for item in supporting if item['promotion_eligible']]
            pairs = []
            for left, right in combinations(eligible, 2):
                rationale, vetoes = independence.evaluate_pair(left, right)
                if rationale is not None:
                    pairs.append(rationale)
                if include_diagnostics:
                    counts['pairs_assessed'] += 1
                    counts['independent_pairs'] += int(rationale is not None)
                    counts['pairs_rejected'] += int(bool(vetoes))
                    counts['pair_vetoes'].update(vetoes)
            official_ids = sorted(item['claim_id'] for item in eligible if official(item))
            if include_diagnostics:
                counts['value_groups_assessed'] += 1
                counts['value_groups_without_official_source'] += int(not official_ids)
                reason = 'no_independent_pair'
                if len(eligible) < 2:
                    reason = 'one_eligible_claim' if eligible else 'no_eligible_claims'
                    counts['value_group_reasons'][reason] += 1
            if not pairs and not official_ids:
                if include_diagnostics:
                    counts['value_groups_without_candidate'] += 1
                    counts['value_group_rejections'][reason] += 1
                continue
            basis = None
            current_ids = []
            if not is_conflict:
                if official_ids:
                    basis, current_ids = 'official', official_ids
                else:
                    current_ids = sorted({cid for pair in pairs if len(pair['source_approvals']) == 2
                                          for cid in pair['claim_ids']})
                    if current_ids:
                        basis = 'independent_agreement'
            first = supporting[0]
            identity_version = VERSION if first['field'] in AVAILABILITY_FIELDS else LEGACY_VERSION
            candidate_id = deterministic_id('collector-fact-candidate', identity_version, group_key, value_key)
            proposed[candidate_id] = {
                'candidate_id': candidate_id, 'venue_id': first['venue_id'],
                'venue_key': first['venue_key'], 'field': first['field'],
                'qualifiers': first['normalization']['qualifiers'],
                'normalized_value': first['normalization']['normalized_value'],
                'normalizer_version': VERSION, 'status': 'fact_candidate',
                'qualification_basis': basis, 'current_supporting_claim_ids': current_ids,
                'rights': 'internal_review_only',
                'review_state': 'awaiting_review' if basis else 'needs_confirmation',
                'conflict_id': conflict_id if is_conflict else None,
                'supporting_claim_ids': sorted(item['claim_id'] for item in supporting),
                'independence_rationale': pairs,
            }

    for stored in existing:
        candidate_id = stored['candidate_id']
        if candidate_id in proposed:
            item = proposed[candidate_id]
            item['supporting_claim_ids'] = sorted(set(item['supporting_claim_ids']) | set(stored['supporting_claim_ids']))
            item['created_at'], item['changed_at'] = stored['created_at'], stored['changed_at']
            item['normalizer_version'] = stored['normalizer_version']
        else:
            item = {**stored, 'review_state': 'evidence_hold', 'independence_rationale': [],
                    'qualification_basis': None, 'current_supporting_claim_ids': []}
            group_key = (item['venue_id'], item['venue_key'], item['field'], stable_json(item['qualifiers']))
            item['conflict_id'] = deterministic_id('collector-conflict', VERSION, group_key) if group_key in conflicting_keys else None
            if item['normalizer_version'] in (VERSION, LEGACY_VERSION):
                matching = [claim['claim_id'] for claim in groups.get(group_key, [])
                            if claim['normalization']['comparison_key'] == stable_json(item['normalized_value'])]
                item['supporting_claim_ids'] = sorted(set(item['supporting_claim_ids']) | set(matching))
            proposed[candidate_id] = item

    for item in evaluated:
        item.pop('source_relationships', None)
    by_id = {item['claim_id']: item for item in evaluated}
    for item in proposed.values():
        item['conflict_state'] = '확인 필요' if item.get('conflict_id') or item['review_state'] == 'needs_confirmation' else None
        item['eligible_supporting_claim_ids'] = [cid for cid in item['supporting_claim_ids']
                                               if cid in by_id and by_id[cid]['promotion_eligible']]
        if not item['qualification_basis']:
            item['verification_label'] = item['conflict_state'] or '미확인'
        else:
            item.pop('verification_label', None)
        item['assessment_digest'] = deterministic_id(
            'collector-assessment', item['review_state'],
            item['supporting_claim_ids'], item['independence_rationale'],
            item['qualification_basis'], item['current_supporting_claim_ids'],
            _assessment_evidence([entry for entry in conflicts if entry['conflict_id'] == item.get('conflict_id')]),
            _assessment_evidence([by_id[cid] for cid in item['supporting_claim_ids'] if cid in by_id]))
    for item in evaluated:
        item.pop('approval', None)
    candidates = sorted(proposed.values(), key=lambda item: item['candidate_id'])
    facts = [{**item, 'status': 'fact', 'supporting_claim_ids': item['current_supporting_claim_ids']}
             for item in candidates if item['qualification_basis']]
    report = {'claims': evaluated, 'conflicts': conflicts, 'fact_candidates': candidates, 'facts': facts,
              'eligibility_reason_counts': dict(sorted(reasons.items())),
              'policy_fingerprint': policy['fingerprint'], 'normalizer_version': VERSION,
              'assessment_fingerprint': deterministic_id('collector-report', policy['fingerprint'],
                                                        _assessment_evidence(evaluated),
                                                        [item['assessment_digest'] for item in candidates]),
              'date_basis': 'seen_at', 'rights': 'internal_review_only', 'auto_publish_to_site': False}
    if include_diagnostics:
        report['by_field'] = by_field
    return report
