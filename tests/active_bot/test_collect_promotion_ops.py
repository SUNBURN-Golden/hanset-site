"""Automatic assessment and counts-only operator commands on disposable state."""
from contextlib import closing
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from hanset_active.collect import CollectError, plan, service, store
from hanset_active.collect.daily_metrics import DailyMetrics
from hanset_active.collect.promotion import assess
from hanset_active.collect.promotion_ops import run_backfill, run_policy_propose
from hanset_active.collect.promotion_policy import load_policy
from hanset_active.collect.service import run_report, run_web
from hanset_active.collect.targets import source_authorization
from hanset_active.config import load_profile
from hanset_active.db import connect as active_connect
from hanset_active.discover.candidates import Candidates, Observation
from hanset_active.fetcher import FetchResult
from hanset_active.search.tavily import SearchLead, SearchOutcome
from tests.active_bot.test_collect_plan import save_targets, venue
from tests.active_bot.test_collect_promotion import (
    A, B, C, HOURS, IG_A, IG_B, add, add_claim, approval, persisted, policy, setup,
)
from tests.active_bot.test_collect_targets import seed_rows
from tests.active_bot.test_collect_web import _targets


@pytest.mark.parametrize('failure', ['missing', 'corrupt', 'permission', 'invalid_targets', 'nested_targets'])
@pytest.mark.parametrize('unrelated', [False, True])
def test_authorization_unavailable_preserves_candidates(setup, monkeypatch, failure, unrelated):
    settings, clock = setup
    active_path = settings.active_dir / 'active.sqlite3'
    active_connect(active_path).close()
    add(settings, A)
    add(settings, B)
    assert run_web(settings, clock=clock, testing=True)['promotion']['changed_candidates'] == 1
    add(settings, C, value={**HOURS, 'hours': '10:00-18:00'})
    before = persisted(settings)
    if unrelated:
        monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(policy(settings, approval('https://other.test'))))
    if failure == 'missing':
        active_path.unlink()
    elif failure == 'corrupt':
        active_path.write_bytes(b'invalid fixture database')
    elif failure == 'invalid_targets':
        (settings.data_dir / 'web_targets.json').write_text('invalid')
    elif failure == 'nested_targets':
        (settings.data_dir / 'web_targets.json').write_text('[' * 5000 + ']' * 5000)
    else:
        image = store._readonly_image

        def unreadable(path):
            if path == active_path:
                raise PermissionError
            return image(path)

        def unavailable(*args, **kwargs):
            raise PermissionError

        monkeypatch.setattr(store, '_readonly_image', unreadable)
        monkeypatch.setattr(plan, '_readonly', unavailable)
    expected = {'reason': 'promotion_authorization_unavailable'}
    if not unrelated:
        expected['warning'] = 'promotion_policy_absent'
    assert run_web(settings, clock=clock, testing=True)['promotion'] == expected
    assert run_backfill(settings, clock=clock, testing=True) == {**expected, 'state': 'error', 'dry_run': True}
    report = run_report(settings, clock=clock, testing=True)
    assert {key: report[key] for key in expected} == expected
    assert len(report['claims']) == 3 and len(report['conflicts']) == 1
    assert report['fact_candidates'] == report['facts'] == []
    assert persisted(settings) == before


@pytest.mark.parametrize('unrelated', [False, True])
@pytest.mark.parametrize('revocation', ['removed', 'fingerprint', 'ambiguous', 'grant'])
def test_receipt_binding_and_grant_revocations(setup, monkeypatch, unrelated, revocation):
    settings, clock = setup
    active_connect(settings.active_dir / 'active.sqlite3').close()
    settings.data_dir.mkdir()
    targets = settings.data_dir / 'web_targets.json'
    _targets(targets, A, venue_id='sample', venue_key='sample')
    target, = plan.assemble_targets(settings, now=clock.now())['authorization']
    kwargs = {'source_type': 'own_site', 'final_url': A, 'domains': target['domains'],
              'authorization': source_authorization(target, A)}
    if revocation == 'grant':
        kwargs = {'source_type': 'third_party', 'grant_scope': 'fixture'}
    bound = add(settings, A, **kwargs)
    add(settings, B, source_type='third_party')
    monkeypatch.setattr('hanset_active.collect.service.Fetcher.fetch', lambda self, url, **kwargs:
                        FetchResult(url, 'forbidden', status=403))
    assert run_web(settings, clock=clock, testing=True)['promotion']['changed_candidates'] == 1
    if unrelated:
        monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(policy(settings, approval(C))))
    data = json.loads(targets.read_text())
    if revocation == 'removed':
        data['targets'] = []
    elif revocation == 'fingerprint':
        data['targets'][0]['official_urls'].append(A + '/additional')
    elif revocation == 'ambiguous':
        data['targets'].append({**data['targets'][0], 'venue_id': 'other', 'venue_key': 'other'})
    else:
        with closing(store.connect(settings.data_dir)) as db, db:
            db.execute('UPDATE web_receipt_scopes SET binding_current=0')
    targets.write_text(json.dumps(data))
    before = persisted(settings)
    dry = run_backfill(settings, clock=clock, testing=True)
    assert (dry['new_candidates'], dry['changed_candidates'], dry['facts_total']) == (0, 1, 0)
    assert dry['exclusions'] == {'source_binding_changed': 1}
    hours = dry['by_field']['hours']
    assert hours['claim_exclusions'] == {'source_binding_changed': 1}
    assert hours['claims_assessed'] == 2 and hours['claims_eligible'] == 1
    assert hours['value_groups_without_candidate'] == 1 and hours['pairs_assessed'] == 0
    assert run_web(settings, clock=clock, testing=True)['promotion']['changed_candidates'] == 1
    report = run_report(settings, clock=clock, testing=True)
    assert report['fact_candidates'][0]['review_state'] == 'evidence_hold'
    assert next(row for row in report['claims'] if row['claim_id'] == bound)['binding_current'] == 0
    after = persisted(settings)
    for table in ('claims', 'receipts', 'fact_candidate_claims'):
        assert after[table] == before[table]


@pytest.fixture
def qualified_search_pair(setup, monkeypatch):
    settings, clock = setup
    active_connect(settings.active_dir / 'active.sqlite3').close()
    settings.data_dir.mkdir()
    targets = settings.data_dir / 'web_targets.json'
    target = {
        'venue_id': 'sample', 'venue_key': 'sample', 'name': 'Sample Spa',
        'official_urls': [], 'official_domains': ['alpha.test'],
        'tavily': {'venue_id': 'sample', 'field': 'hours'},
    }

    def write_targets(entries):
        targets.write_text(json.dumps({'schema_version': 1, 'targets': entries}))

    write_targets([target])
    path = policy(settings, approval(A, review_only=True), approval(B, review_only=True))
    monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(path))
    bound = add(settings, A, source_type='third_party', final_url=A,
                hash_version=store.FULL_HASH_VERSION, grant_scope='default')
    other = add(settings, B, source_type='third_party')
    monkeypatch.setattr('hanset_active.collect.service.Fetcher.fetch', lambda self, url, **kwargs:
                        FetchResult(url, 'forbidden', status=403))

    def search(*args, **kwargs):
        return SearchOutcome('ok', 'ok', leads=(SearchLead(A, '', ''),))

    assert run_web(settings, clock=clock, testing=True, search=search)['promotion']['changed_candidates'] == 1
    return write_targets, target, search, bound, other


@pytest.mark.parametrize('revocation', ['removed_target', 'empty_domains'])
def test_readonly_assessment_reconciles_removed_search_grant(setup, qualified_search_pair, revocation):
    settings, clock = setup
    write_targets, target, _, bound, _ = qualified_search_pair
    baseline = run_backfill(settings, clock=clock, testing=True)
    assert (baseline['changed_candidates'], baseline['facts_total']) == (0, 1)
    assert len(run_report(settings, clock=clock, testing=True)['facts']) == 1
    metrics = DailyMetrics(settings.data_dir.parent, settings, clock, testing=True)
    day = clock.now().date()
    metrics._capture(day)
    assert json.loads(metrics._path(day).read_text())['facts_total'] == 1
    write_targets([] if revocation == 'removed_target' else [{**target, 'official_domains': []}])

    def files(*directories):
        return {path: (path.read_bytes(), path.stat().st_mtime_ns)
                for directory in directories for path in directory.iterdir() if path.is_file()}

    before = files(settings.data_dir, settings.active_dir)
    dry = run_backfill(settings, clock=clock, testing=True)
    assert dry['reason'] == 'ok' and dry['claims_assessed'] == 2
    assert (dry['new_candidates'], dry['changed_candidates'], dry['facts_total']) == (0, 1, 0)
    assert dry['exclusions'] == {'source_binding_changed': 1}

    report = run_report(settings, clock=clock, testing=True)
    assert report['facts'] == []
    candidate, = report['fact_candidates']
    assert candidate['review_state'] == 'evidence_hold'
    claim = next(row for row in report['claims'] if row['claim_id'] == bound)
    assert claim['binding_current'] == 0 and claim['eligibility_reasons'] == ['source_binding_changed']
    assert files(settings.data_dir, settings.active_dir) == before
    metrics._capture(day)
    observed = json.loads(metrics._path(day).read_text())
    assert (observed['facts_total'], observed['unverified_total'], observed['fact_candidates_total']) == (0, 2, 1)
    assert files(settings.data_dir) == {path: state for path, state in before.items() if path.parent == settings.data_dir}

    assert run_web(settings, clock=clock, testing=True)['promotion']['changed_candidates'] == 1
    with closing(store.connect_readonly(settings.data_dir)) as db:
        assert store.stored_candidates(db)[0]['review_state'] == 'evidence_hold'


def test_web_reconciles_search_grant_removed_during_collection(setup, monkeypatch, qualified_search_pair):
    settings, clock = setup
    write_targets, _, search, bound, other = qualified_search_pair
    with closing(store.connect_readonly(settings.data_dir)) as db:
        before, = store.stored_candidates(db)
    assert before['qualification_basis'] == 'independent_agreement'
    assert before['current_supporting_claim_ids'] == before['supporting_claim_ids'] == sorted([bound, other])
    collect = service._run_web

    def remove_target_after_collection(*args, **kwargs):
        result = collect(*args, **kwargs)
        with closing(store.connect_readonly(settings.data_dir)) as db:
            assert db.execute("SELECT binding_current FROM web_receipt_scopes WHERE scope='default'").fetchone()[0] == 1
        write_targets([])
        return result

    monkeypatch.setattr(service, '_run_web', remove_target_after_collection)
    assert run_web(settings, clock=clock, testing=True, search=search)['promotion']['changed_candidates'] == 1
    with closing(store.connect_readonly(settings.data_dir)) as db:
        candidate, = store.stored_candidates(db)
        assert next(row for row in store.read_claims(db) if row['claim_id'] == bound)['binding_current'] == 1
    assert candidate['candidate_id'] == before['candidate_id']
    assert candidate['review_state'] == 'evidence_hold'
    assert candidate['qualification_basis'] is None
    assert candidate['current_supporting_claim_ids'] == []
    assert candidate['supporting_claim_ids'] == before['supporting_claim_ids']
    report = run_report(settings, clock=clock, testing=True)
    assert report['facts'] == []
    claim = next(row for row in report['claims'] if row['claim_id'] == bound)
    assert claim['eligibility_reasons'] == ['source_binding_changed']
    dry = run_backfill(settings, clock=clock, testing=True)
    assert dry['facts_total'] == dry['changed_candidates'] == 0
    assert dry['exclusions'] == {'source_binding_changed': 1}


@pytest.mark.parametrize('same_venue', [True, False])
@pytest.mark.parametrize('source,website', [
    (B, B),
    ('https://sample-alias.kr/hours', 'https://www.sample-alias.kr'),
])
def test_ownership_combines_manual_and_recorded_domains_by_resolved_identity(
        setup, monkeypatch, same_venue, source, website):
    settings, clock = setup
    with closing(active_connect(settings.active_dir / 'active.sqlite3')) as active:
        recorded = venue(active, 1)
    settings.data_dir.mkdir()
    save_targets(settings.data_dir / 'web_targets.json', [{
        'venue_id': 'manual', 'venue_key': 'manual', 'name': recorded['name'] if same_venue else 'Manual Spa',
        'urls': [A], 'domains': {'alpha.test'}, 'tavily': None,
    }])
    claim_identity = {key: recorded[key] for key in ('venue_id', 'venue_key')}
    for url in (A, source):
        add(settings, url, source_type='third_party', **claim_identity)
    path = policy(settings, *(approval(url, review_only=True, **claim_identity) for url in (A, source)))
    monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(path))

    http_website = website.replace('https://', 'http://', 1)
    for state, stored_website in (('active', website), ('active', http_website), ('closed', http_website)):
        with closing(active_connect(settings.active_dir / 'active.sqlite3')) as active, active:
            active.execute('UPDATE venues SET website=?,state=? WHERE venue_id=?',
                           (stored_website, state, recorded['venue_id']))
        dry = run_backfill(settings, clock=clock, testing=True)
        report = run_report(settings, clock=clock, testing=True)
        assert dry['reason'] == report['reason'] == 'ok'
        assert dry['exclusions'] == {}
        if same_venue:
            assert dry['new_candidates'] == dry['facts_total'] == 0
            assert report['fact_candidates'] == report['facts'] == []
        else:
            assert dry['new_candidates'] == dry['facts_total'] == 1
            fact, = report['facts']
            assert fact['qualification_basis'] == 'independent_agreement'


@pytest.mark.parametrize('ownership_source', ['promoted', 'frozen_seed'])
def test_closed_venue_retains_derived_ownership(setup, monkeypatch, ownership_source):
    settings, clock = setup
    active_path = settings.active_dir / 'active.sqlite3'
    with closing(active_connect(active_path)) as active, active:
        recorded = venue(active, 1)
        active.execute('UPDATE venues SET website=? WHERE venue_id=?',
                       ('http://alpha.test/', recorded['venue_id']))
        if ownership_source == 'promoted':
            candidates = Candidates(active, clock, profile=load_profile())
            candidates.record(Observation(recorded['name'], 'sauna', 'tavily', B,
                                          fetch_url=B, ownership='verified_site', single_venue=True,
                                          matched_identity=('venue', recorded['venue_id'])))
            expected_urls = [B]
        else:
            seed_rows(active, recorded, domain='beta.test')
            expected_urls = ['https://beta.test']

    claim_identity = {key: recorded[key] for key in ('venue_id', 'venue_key')}
    for url in (A, B):
        add(settings, url, source_type='third_party', final_url=url, **claim_identity)
    path = policy(settings, *(approval(url, review_only=True, **claim_identity) for url in (A, B)))
    monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(path))

    for state in ('active', 'closed'):
        if state == 'closed':
            with closing(active_connect(active_path)) as active, active:
                active.execute('UPDATE venues SET state=? WHERE venue_id=?', (state, recorded['venue_id']))
        inventory = plan.assemble_targets(settings, now=clock.now(), include_watchlist=False)
        assert [target['official_urls'] for target in inventory['authorization']] == (
            [expected_urls] if state == 'active' else [])

        report = run_report(settings, clock=clock)
        dry = run_backfill(settings, clock=clock)
        assert report['reason'] == dry['reason'] == 'ok'
        assert len(report['claims']) == dry['claims_assessed'] == 2
        assert report['eligibility_reason_counts'] == dry['exclusions'] == {}
        assert report['fact_candidates'] == report['facts'] == []
        assert dry['new_candidates'] == dry['fact_candidates_total'] == dry['facts_total'] == 0


@pytest.mark.parametrize('endpoint', ['requested_url', 'final_url'])
def test_http_receipt_endpoint_is_ineligible(setup, endpoint):
    settings, clock = setup
    add(settings, A, source_type='third_party', requested_url=A, final_url=A)
    with closing(store.connect_readonly(settings.data_dir)) as db:
        claim, = store.read_claims(db)
    approved = load_policy(policy(settings, approval(A, review_only=True)), today=clock.now().date())
    result = assess([claim], [], approved, now=clock.now(), testing=True)
    assert result['claims'][0]['promotion_eligible']
    # The receipt writer rejects HTTP, so exercise legacy endpoints in memory.
    result = assess([{**claim, endpoint: A.replace('https://', 'http://', 1)}], [],
                    approved, now=clock.now(), testing=True)
    assert result['claims'][0]['eligibility_reasons'] == ['invalid_source_url']


@pytest.mark.parametrize('case,exclusion', [
    ('instagram_pair', None), ('same_domain', None), ('redirect_overlap', None), ('same_hash', None),
    ('unsupported_suffix', 'source_domain_unreviewed'), ('suffix_only', 'source_domain_unreviewed'),
    ('ip', 'source_domain_unreviewed'), ('malformed_host', 'invalid_source_url'),
    ('manual_chain', None), ('recorded_chain', None), ('naver_family', None),
    ('reviewed_mirror', None), ('redirect_to_reviewed_mirror', None),
    ('redirect_to_ambiguous_approval', 'ambiguous_source_approval'),
    ('ambiguous_origin', 'source_origin_ambiguous'), ('qualifier', None),
    ('rules', 'model_confirmation_required'), ('instagram_unapproved', 'source_not_approved'),
    ('ambiguous_approval', 'ambiguous_source_approval'), ('venue_mismatch', 'venue_approval_mismatch'),
])
def test_ineligible_or_related_claims_do_not_pair(setup, monkeypatch, case, exclusion):
    settings, clock = setup
    left, right, left_metadata, right_metadata, approvals = A, B, {}, {}, []
    with closing(active_connect(settings.active_dir / 'active.sqlite3')) as active:
        if case in ('recorded_chain', 'same_domain'):
            for n, url in enumerate((A, B) if case == 'recorded_chain' else (A,)):
                target = venue(active, n)
                with active:
                    active.execute('UPDATE venues SET website=?,domains=? WHERE venue_id=?',
                                   (url, json.dumps(['chain.test']), target['venue_id']))
    if case == 'same_domain':
        right = 'https://sub.alpha.test/other'
    elif case == 'redirect_overlap':
        left_metadata['final_url'] = B + '/?utm_source=fixture'
        right_metadata['final_url'] = C
    elif case == 'same_hash':
        left_metadata['text_hash'] = right_metadata['text_hash'] = 'synthetic duplicate'
    elif case in ('unsupported_suffix', 'suffix_only', 'ip', 'malformed_host'):
        host = {'unsupported_suffix': 'review.xyz', 'suffix_only': 'co.kr', 'ip': '198.18.0.1',
                'malformed_host': 'invalid-.com'}[case]
        right = f'https://{host}/hours'
    elif case == 'manual_chain':
        settings.data_dir.mkdir()
        save_targets(settings.data_dir / 'web_targets.json', [
            {'venue_id': 'sample', 'venue_key': 'sample', 'name': 'Sample Spa', 'urls': [url],
             'domains': {domain}, 'tavily': None} for url, domain in ((A, 'alpha.test'), (B, 'beta.test'))])
        approvals = [approval(A), approval(B)]
    elif case == 'naver_family':
        left, right = 'https://blog.naver.com/sample', 'https://sample.pstatic.net/hours'
        from hanset_active.collect.promotion_policy import load_policy
        mixed = load_policy(policy(settings, approval(A), approval(left, review_only=True),
                                   approval(right, review_only=True)))
        assert mixed['retired'] == 2 and [row['source_url'] for row in mixed['approvals']] == [A]
        return
    elif case in ('reviewed_mirror', 'redirect_to_reviewed_mirror', 'ambiguous_origin',
                  'redirect_to_ambiguous_approval'):
        alias = 'https://beta.test/reviewed'
        approvals = [approval(A, group='reviewed-origin'), approval(alias, group='reviewed-origin')]
        if case in ('redirect_to_reviewed_mirror', 'redirect_to_ambiguous_approval'):
            right, right_metadata = C, {'final_url': alias}
            if case == 'redirect_to_ambiguous_approval':
                approvals.append(approval(alias, group='different-origin'))
        elif case == 'ambiguous_origin':
            approvals.append(approval('https://beta.test/unrelated', group='different-origin'))
    elif case == 'qualifier':
        right_metadata['value'] = {**HOURS, 'scope': 'weekend'}
    elif case == 'rules':
        right_metadata['disposition'] = 'rules_only'
    elif case == 'instagram_pair':
        left, right = IG_A, IG_B
        approvals = [approval(left), approval(right)]
    elif case == 'instagram_unapproved':
        right = IG_A
    elif case == 'ambiguous_approval':
        approvals = [approval(B), approval(B)]
    elif case == 'venue_mismatch':
        approvals = [approval(B, venue_key='different')]
    add(settings, left, **left_metadata)
    if case == 'malformed_host':
        # Unsafe host syntax must be rejected even before promotion.
        from hanset_active.collect import CollectError
        with pytest.raises(CollectError):
            add(settings, right, **right_metadata)
        return
    add(settings, right, **right_metadata)
    if approvals:
        monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(policy(settings, *approvals)))
    result = run_backfill(settings, clock=clock, testing=True)
    assert result['reason'] == 'ok'
    assert result['new_candidates'] == result['facts_total'] == result['conflict_groups'] == 0
    assert result['exclusions'] == ({exclusion: 1} if exclusion else {})
    hours = result['by_field']['hours']
    assert hours['claims_assessed'] == 2 and hours['claims_eligible'] == 2 - bool(exclusion)
    assert hours['claim_exclusions'] == ({exclusion: 1} if exclusion else {})
    vetoes = {
        'instagram_pair': ['no_web_source', 'overlapping_domain', 'shared_document_origin'],
        'same_domain': ['shared_owner', 'overlapping_domain'],
        'redirect_overlap': ['shared_endpoint', 'overlapping_domain'],
        'same_hash': ['same_content_hash'],
        'manual_chain': ['shared_owner'],
        'recorded_chain': ['shared_owner'],
        'reviewed_mirror': ['shared_document_origin'],
        'redirect_to_reviewed_mirror': ['shared_document_origin'],
    }.get(case, [])
    assert hours['pairs_assessed'] == hours['pairs_rejected'] == int(bool(vetoes))
    assert hours['pair_vetoes'] == dict.fromkeys(vetoes, 1)
    groups = 2 if case == 'qualifier' else 1
    assert hours['qualifier_groups_assessed'] == hours['value_groups_assessed'] == groups
    assert hours['value_groups_without_candidate'] == hours['value_groups_without_official_source'] == groups
    assert hours['value_group_rejections'] == ({'no_independent_pair': 1} if vetoes
                                               else {'one_eligible_claim': groups})
    assert hours['value_group_reasons'] == ({} if vetoes else {'one_eligible_claim': groups})


def test_backfill_field_report_ranks_reasons_and_includes_zero_inputs(setup):
    settings, clock = setup
    active_connect(settings.active_dir / 'active.sqlite3').close()
    for url in (A, B):
        add(settings, url, field='tattoo_policy', value='allowed', disposition='rules_only')
    add(settings, 'https://review.xyz/policy', field='tattoo_policy', value='allowed')
    add(settings, 'https://example.com/entry', field='foreigner_policy', value='accepted')
    before = persisted(settings)
    report = run_backfill(settings, clock=clock, testing=True)
    assert report['claims_assessed'] == 4 and report['claims_eligible'] == 1
    assert report['top_rejection_reasons'] == [
        {'stage': 'claim', 'reason': 'model_confirmation_required', 'count': 2},
        {'stage': 'value_group', 'reason': 'no_eligible_claims', 'count': 1},
        {'stage': 'value_group', 'reason': 'one_eligible_claim', 'count': 1},
        {'stage': 'claim', 'reason': 'source_domain_unreviewed', 'count': 1},
    ]
    output = cli(settings, 'backfill', '--dry-run')
    assert output.returncode == 0 and json.loads(output.stdout) == report
    fields = report['by_field']
    tattoo = fields['tattoo_policy']
    assert tattoo['claims_assessed'] == 3 and tattoo['claims_eligible'] == 0
    assert tattoo['claim_exclusions'] == {'model_confirmation_required': 2, 'source_domain_unreviewed': 1}
    assert tattoo['value_group_reasons'] == {'no_eligible_claims': 1}
    assert fields['foreigner_policy']['value_group_reasons'] == {'one_eligible_claim': 1}
    for field in ('hours', 'price_day_pass', 'rapid_cold_plunge', 'drop_in_available',
                  'sauna_temp_c', 'cold_bath_temp_c'):
        assert not any(fields[field].values())
    assert not any(marker in json.dumps(report) for marker in ('https://', 'sample', 'allowed', 'accepted'))
    assert persisted(settings) == before


@pytest.mark.parametrize('redirect_origin', [
    'shared', 'distinct', 'ambiguous', 'duplicate_url', 'owned_alias', 'exact_over_alias',
])
def test_approved_claim_pair_resolves_origin_for_each_redirect_endpoint(setup, monkeypatch, redirect_origin):
    settings, clock = setup
    active_connect(settings.active_dir / 'active.sqlite3').close()
    add(settings, A, final_url=C, source_type='third_party', text_hash='first')
    add(settings, B, source_type='third_party', text_hash='second')
    rows = [approval(A, review_only=True, group='first-origin'),
            approval(B, review_only=True, group='second-origin')]
    if redirect_origin in ('owned_alias', 'exact_over_alias'):
        alias = 'https://mirror.test/reviewed'
        save_targets(settings.data_dir / 'web_targets.json', [{
            'venue_id': 'sample', 'venue_key': 'sample', 'name': 'Sample Spa',
            'urls': [alias], 'domains': {'gamma.test', 'mirror.test'}, 'tavily': None,
        }])
        rows.append(approval(alias, review_only=True, group='second-origin'))
        if redirect_origin == 'exact_over_alias':
            rows.append(approval(C, review_only=True, group='redirect-origin'))
    else:
        rows.append(approval('https://gamma.test/reviewed', review_only=True,
                             group='second-origin' if redirect_origin in ('shared', 'duplicate_url') else 'redirect-origin'))
    if redirect_origin == 'ambiguous':
        rows.append(approval('https://gamma.test/another', review_only=True, group='another-origin'))
    elif redirect_origin == 'duplicate_url':
        rows.append(approval('https://gamma.test/reviewed', review_only=True, group='another-origin'))
    monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(policy(settings, *rows)))

    result = run_backfill(settings, clock=clock, testing=True)
    assert result['reason'] == 'ok'
    report = run_report(settings, clock=clock, testing=True)
    if redirect_origin in ('distinct', 'exact_over_alias'):
        assert result['new_candidates'] == result['facts_total'] == 1
        fact, = report['facts']
        assert fact['qualification_basis'] == 'independent_agreement'
        candidate, = report['fact_candidates']
        rationale, = candidate['independence_rationale']
        assert rationale['document_origin_groups'] == ['first-origin', 'redirect-origin', 'second-origin']
        assert [row['source_url'] for row in rationale['source_approvals']] == [A, B]
    else:
        assert result['new_candidates'] == result['facts_total'] == 0
        assert report['fact_candidates'] == report['facts'] == []
        assert result['exclusions'] == (
            {} if redirect_origin in ('shared', 'owned_alias') else {'source_origin_ambiguous': 1})


@pytest.mark.parametrize('first', [A, IG_A])
def test_mixed_agreement_stays_pending(setup, monkeypatch, first):
    settings, clock = setup
    active_connect(settings.active_dir / 'active.sqlite3').close()
    a, b = add(settings, first), add(settings, B)
    monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(policy(settings, approval(first))))
    report = run_report(settings, clock=clock, testing=True)
    candidate, = report['fact_candidates']
    rationale, = candidate['independence_rationale']
    assert rationale['claim_ids'] == sorted([a, b])
    assert [item['source_url'] for item in rationale['source_approvals']] == [first]
    assert candidate['qualification_basis'] is None and candidate['current_supporting_claim_ids'] == []
    assert candidate['verification_label'] == '확인 필요' and report['facts'] == []


def test_only_approvals_in_the_independent_pair_can_qualify(setup, monkeypatch):
    settings, clock = setup
    active_connect(settings.active_dir / 'active.sqlite3').close()
    add(settings, A, text_hash='duplicate')
    b = add(settings, 'https://alpha.test/another')
    c = add(settings, C, text_hash='duplicate')
    monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(policy(settings, approval(A))))
    report = run_report(settings, clock=clock, testing=True)
    candidate, = report['fact_candidates']
    rationale, = candidate['independence_rationale']
    assert rationale['claim_ids'] == sorted([b, c]) and rationale['source_approvals'] == []
    assert candidate['qualification_basis'] is None and report['facts'] == []
    observation = {**HOURS, 'hours': '10:00-18:00'}
    d = add(settings, B, value=observation, seen='2026-11-09T03:00:00+00:00')
    report = run_report(settings, clock=clock, testing=True)
    conflict, = report['conflicts']
    assert len(conflict['claim_ids']) == 4 and conflict['claim_ids'] == conflict['newest_claim_ids']
    assert d in conflict['claim_ids'] and {value['hours'] for value in conflict['values']} == {'09:00-17:00', '10:00-18:00'}
    disputed, = report['fact_candidates']
    assert disputed['candidate_id'] == candidate['candidate_id'] and disputed['conflict_id'] == conflict['conflict_id']


def test_freshness_does_not_change_a_pending_candidate(setup):
    settings, clock = setup
    active_connect(settings.active_dir / 'active.sqlite3').close()
    add(settings, A)
    add(settings, B)
    assert run_web(settings, clock=clock, testing=True)['promotion']['changed_candidates'] == 1
    before = persisted(settings)
    clock.sleep(91 * 86400)
    assert run_backfill(settings, clock=clock, testing=True)['changed_candidates'] == 0
    assert run_web(settings, clock=clock, testing=True)['promotion']['changed_candidates'] == 0
    report = run_report(settings, clock=clock, testing=True)
    assert {claim['freshness'] for claim in report['claims']} == {'오래됨'}
    assert persisted(settings) == before


def cli(settings, *args):
    env = {**os.environ, 'HANSET_IG_DIR': str(settings.data_dir),
           'HANSET_ACTIVE_DIR': str(settings.active_dir), 'HANSET_TWIN_DIR': str(settings.twin_dir),
           'HANSET_DEEPSEEK_MODEL': 'irrelevant-to-review'}
    return subprocess.run([sys.executable, '-m', 'hanset_active', 'collect', *map(str, args)],
                          env=env, capture_output=True, text=True, check=False)


def test_policy_proposal_filters_inventory_and_uses_exclusive_private_output(setup, monkeypatch):
    from tests.active_bot.test_collect_targets import eligible

    settings, clock = setup
    settings.data_dir.mkdir()
    with closing(active_connect(settings.active_dir / 'active.sqlite3')) as db:
        venue(db, 1)
        eligible(db, 2, domains=['identity.com'])
        for n, url in enumerate(('https://spa.chosun.com/hours', 'https://blog.naver.com/fixture',
                                 'https://www.instagram.com/unattested.venue/'), start=3):
            eligible(db, n, website=url)
            seed_rows(db, name=f'Discovery {n}', website=url, approved=False)

        zeta = eligible(db, 7, website='https://zeta.com/hours')
        alpha = eligible(db, 6, website='https://alpha.com/hours')

    def target(vid, name, domain):
        return {'venue_id': vid, 'venue_key': vid, 'name': name, 'domains': {domain},
                'urls': [f'https://{domain}/hours'], 'tavily': None}

    rows = [dict(zeta, urls=['https://zeta.com/hours'], domains={'zeta.com'}),
            dict(alpha, urls=['https://alpha.com/hours'], domains={'alpha.com'}),
            target('sample', 'Sample Spa', 'sample.test'),
            target('ambiguous', 'Unmatched', 'unique.com'), target('ambiguous', 'Fixture 1', 'identity.com'),
            target('duplicate-a', 'Duplicate A', 'duplicate.com'), target('duplicate-b', 'Duplicate B', 'duplicate.com')]
    targets_file = settings.data_dir / 'web_targets.json'
    save_targets(targets_file, rows)
    targets = plan.assemble_targets(settings, now=clock.now(), include_watchlist=False)['authorization']
    ambiguous = next(row for row in targets if row['venue_id'] == 'ambiguous')
    assert ambiguous['manual_identity_ambiguous']
    assert not source_authorization(ambiguous, 'https://unique.com/hours')
    # The recorded domain used for the ambiguous manual identity is not itself a proposal.
    with closing(active_connect(settings.active_dir / 'active.sqlite3')) as db, db:
        db.execute("DELETE FROM gaps WHERE venue_id='v002'")
    draft = settings.data_dir.parent / 'draft.json'
    result = cli(settings, 'policy', 'propose', '--out', draft)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['proposed_approvals'] == 2
    data = json.loads(draft.read_text())
    assert data['approvals'] == [
        {**approval(url, venue_id=row['venue_id'], venue_key=row['venue_key']),
         'domain_boundary_reviewed': False, 'approved_at': ''}
        for row, url in [(alpha, 'https://alpha.com/hours'), (zeta, 'https://zeta.com/hours')]]
    assert [(r['approval_index'], r['venue_name']) for r in data['reviews']] == [
        (0, alpha['name']), (1, zeta['name'])]
    assert all('웹사이트' in r['reason'] for r in data['reviews'])
    assert draft.stat().st_mode & 0o777 == 0o600
    with pytest.raises(CollectError, match='promotion_policy_invalid'):
        load_policy(draft)
    save_targets(targets_file, list(reversed(rows)))
    other = draft.with_name('draft2.json')
    assert run_policy_propose(settings, out=other, clock=clock)['proposed_approvals'] == 2
    assert other.read_bytes() == draft.read_bytes()
    live = settings.data_dir / 'promotion_policy.json'
    override = draft.with_name('configured.json')
    monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(override))
    symlink = draft.with_name('draft-link.json')
    symlink.symlink_to(live)
    parent_link = draft.with_name('directory-link')
    parent_link.symlink_to(settings.data_dir, target_is_directory=True)
    alias = settings.data_dir / '..' / override.name
    for path in (draft, live, override, alias, symlink, parent_link / 'new.json'):
        assert run_policy_propose(settings, out=path, clock=clock)['reason'] == 'promotion_draft_path_refused'
    assert not live.exists() and not override.exists() and not (settings.data_dir / 'new.json').exists()
    assert draft.read_bytes() == other.read_bytes()


def test_commands_do_not_create_empty_state_or_draft(setup, monkeypatch):
    settings, clock = setup
    cli_result = cli(settings, 'backfill', '--dry-run')
    assert cli_result.returncode == 0
    result = json.loads(cli_result.stdout)
    assert result['claims_assessed'] == result['fact_candidates_total'] == 0
    assert result['top_rejection_reasons'] == []
    assert len(result['by_field']) == 13
    assert all(not any(counts.values()) for counts in result['by_field'].values())
    assert result['warning'] == 'promotion_policy_absent'
    assert cli(settings, 'backfill').returncode == 2
    assert not settings.data_dir.exists() and not settings.active_dir.exists()
    active_connect(settings.active_dir / 'active.sqlite3').close()
    draft = settings.data_dir.parent / 'unused.json'
    assert run_policy_propose(settings, out=draft, clock=clock) == {
        'state': 'ok', 'reason': 'ok', 'targets': 0, 'proposed_approvals': 0}
    assert not draft.exists() and not settings.data_dir.exists()
    monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(draft))
    assert run_backfill(settings, clock=clock)['reason'] == 'promotion_policy_invalid'


@pytest.mark.parametrize('with_shm', [True, False])
def test_backfill_reads_both_committed_wals_without_touching_files(setup, monkeypatch, with_shm):
    settings, clock = setup
    active_path = settings.active_dir / 'active.sqlite3'
    claims_path = settings.data_dir / 'collector.sqlite3'
    first, second = 'https://alpha.com/hours', 'https://beta.com/hours'

    def freshness():
        return {path.relative_to(settings.data_dir.parent): (path.read_bytes(), path.stat().st_mtime_ns)
                for directory in (settings.data_dir, settings.active_dir) for path in directory.iterdir()}

    with closing(active_connect(active_path)) as active, closing(store.connect(settings.data_dir)) as claims:
        for db in (active, claims):
            assert db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
            db.execute('PRAGMA wal_autocheckpoint=0')
        resolved = venue(active, 1)
        _targets(settings.data_dir / 'web_targets.json', first, name=resolved['name'],
                 venue_id='unresolved', venue_key='unresolved')
        target = {**resolved, 'urls': [first], 'official_urls': [first], 'domains': {'alpha.com'}}
        ident = {key: target[key] for key in ('venue_id', 'venue_key')}
        add_claim(claims, first, final_url=first, authorization=source_authorization(target, first),
                  domains=target['domains'], **ident)
        add_claim(claims, second, source_type='third_party', **ident)
        for path in (active_path, claims_path):
            assert path.with_name(path.name + '-wal').stat().st_size > 32
            shm = path.with_name(path.name + '-shm')
            assert shm.exists()
            if not with_shm:
                shm.unlink()
        before = freshness()
        real_connect = sqlite3.connect

        def in_memory_only(location, *args, **kwargs):
            assert location == ':memory:'
            return real_connect(location, *args, **kwargs)

        monkeypatch.setattr(sqlite3, 'connect', in_memory_only)
        report = run_backfill(settings, clock=clock)
        assert report['claims_assessed'] == 2 and report['new_candidates'] == 1
        assert report['facts_total'] == report['changed_candidates'] == 0
        cli_result = cli(settings, 'backfill', '--dry-run')
        assert cli_result.returncode == 0, cli_result.stderr
        assert json.loads(cli_result.stdout) == report
        assert freshness() == before


def test_successful_official_group_excludes_only_its_group_rejection(setup):
    settings, clock = setup
    active_connect(settings.active_dir / 'active.sqlite3').close()
    settings.data_dir.mkdir()
    _targets(settings.data_dir / 'web_targets.json', A, venue_id='sample', venue_key='sample')
    target, = plan.assemble_targets(settings, now=clock.now(), testing=True)['authorization']
    add(settings, A, source_type='own_site', requested_url=A, final_url=A, domains=target['domains'],
        authorization=source_authorization(target, A, testing=True), testing=True, text_hash='shared',
        hash_version=store.FULL_HASH_VERSION, grant_scope='default')
    (settings.data_dir / 'promotion_policy.json').write_bytes(policy(settings, approval(A)).read_bytes())
    add(settings, B, value={**HOURS, 'scope': 'weekend'})
    mixed = run_backfill(settings, clock=clock, testing=True)
    hours = mixed['by_field']['hours']
    assert mixed['new_candidates'] == 1
    assert hours['value_group_reasons'] == {'one_eligible_claim': 2}
    assert hours['value_group_rejections'] == {'one_eligible_claim': 1}
    single = {'stage': 'value_group', 'reason': 'one_eligible_claim', 'count': 1}
    assert mixed['top_rejection_reasons'] == [single]
    add(settings, C, text_hash='shared')
    paired = run_backfill(settings, clock=clock, testing=True)
    assert paired['new_candidates'] == 1
    assert paired['top_rejection_reasons'] == [single, {'stage': 'pair', 'reason': 'same_content_hash', 'count': 1}]


@pytest.mark.parametrize('veto', [
    'no_web_source', 'shared_endpoint', 'shared_owner', 'shared_document_origin',
    'overlapping_domain', 'same_content_hash',
])
def test_each_independence_veto_preserves_pair_contract(veto):
    from hanset_active.collect.independence import Independence

    def evidence(name):
        return {'claim_id': name, 'source_kind': 'web', 'approval': None, 'content_hash': name,
                'source_relationships': {'urls': [name], 'owners': {name}, 'origins': {name},
                                         'domains': {name + '.test'}}}

    left, right = evidence('first'), evidence('second')
    rationale, reasons = Independence.evaluate_pair(left, right)
    assert rationale == Independence.pair(left, right) and rationale['claim_ids'] == ['first', 'second']
    assert not reasons
    if veto == 'no_web_source':
        left['source_kind'] = right['source_kind'] = 'instagram'
    elif veto == 'same_content_hash':
        right['content_hash'] = left['content_hash']
    else:
        key = {'shared_endpoint': 'urls', 'shared_owner': 'owners', 'shared_document_origin': 'origins',
               'overlapping_domain': 'domains'}[veto]
        right['source_relationships'][key] = left['source_relationships'][key]
    assert Independence.pair(left, right) is None
    assert Independence.evaluate_pair(left, right) == (None, [veto])


def test_ranking_aggregates_fields_and_preserves_all_reasons():
    from hanset_active.collect.promotion import FIELD_REASONS, empty_diagnostics
    from hanset_active.collect.promotion_ops import _top_rejections

    fields = empty_diagnostics()
    reasons = sorted(FIELD_REASONS['claim_exclusions'])
    fields['hours']['claim_exclusions'].update(reversed(reasons))
    fields['closures']['claim_exclusions'][reasons[-1]] = 1
    ranked = _top_rejections(fields)
    assert ranked[0] == {'stage': 'claim', 'reason': reasons[-1], 'count': 2}
    assert [entry['reason'] for entry in ranked[1:]] == reasons[:9]
    assert sorted(fields['hours']['claim_exclusions']) == reasons


def _proposal_inventory(settings, rows):
    from tests.active_bot.test_collect_targets import eligible
    from hanset_active.util.urls import registrable_domain

    settings.data_dir.mkdir()
    targets = []
    with closing(active_connect(settings.active_dir / 'active.sqlite3')) as db:
        for n, (name, key, urls) in enumerate(rows, 1):
            target = eligible(db, n, website=urls[0])
            with db:
                db.execute('UPDATE venues SET name=?,venue_key=? WHERE venue_id=?',
                           (name, key, target['venue_id']))
            targets.append(dict(target, name=name, venue_key=key, urls=urls, official_urls=urls,
                                domains={registrable_domain(url) for url in urls}))
    save_targets(settings.data_dir / 'web_targets.json', targets)
    return targets


_REJECTIONS = [
    ('Goon Sauna Tickets Yongin', 'goonsaunaticketsyongin::',
     ['https://feverup.com', 'https://feverup.com/m/637976/en']),
    ('Nami Island Pig Dream Spa Pension Meeting Room Reserve',
     'namiislandpigdreamspapensionmeetingroomreserve::', ['https://hotelincn.com/room']),
    ('Feverup Spa', 'feverupspa::', ['https://www.feverup.com']),
    ('Sample Spa', 'samplespa::', ['https://unrelated.test']),
    ('Example Sauna', 'examplesauna::', ['https://sauna.test/']),
    ('Example Gym', 'CrossFitList::', ['https://crossfitlist.com']),
]


@pytest.mark.parametrize('index,code', [
    (0, 'listing_venue_key'), (1, 'listing_venue_key'), (2, 'third_party_domain'),
    (3, 'unverified_root'), (4, 'unverified_root'), (5, 'listing_venue_key'),
])
def test_review_only_draft_is_private_bounded_and_noninstallable(setup, monkeypatch, index, code):
    settings, clock = setup
    _proposal_inventory(settings, [_REJECTIONS[index]])
    draft = settings.data_dir.parent / 'review.json'
    assert run_policy_propose(settings, out=draft, clock=clock)['proposed_approvals'] == 0
    data = json.loads(draft.read_text())
    assert data['approvals'] == [] and data['schema_version'] == 1
    assert [r['source_url'] for r in data['reviews']] == [url.rstrip('/') for url in _REJECTIONS[index][2]]
    for row in data['reviews']:
        assert row['decision'] == 'skipped' and row['approval_index'] is None
        assert row['reason_code'] == code and row['reason']
        assert row['venue_key'] == _REJECTIONS[index][1]
    assert draft.stat().st_mode & 0o777 == 0o600
    with pytest.raises(CollectError, match='promotion_policy_invalid'):
        load_policy(draft)
    assert run_policy_propose(settings, out=draft, clock=clock)['reason'] == 'promotion_draft_path_refused'
    smaller = draft.with_name('small.json')
    monkeypatch.setattr('hanset_active.collect.promotion_ops.MAX_POLICY_BYTES', draft.stat().st_size - 1)
    assert run_policy_propose(settings, out=smaller, clock=clock)['reason'] == 'promotion_draft_too_large'
    assert not smaller.exists()


def test_mixed_proposals_are_stable_and_manual(setup):
    settings, clock = setup
    targets = _proposal_inventory(settings, _REJECTIONS + [
        ('Owned Spa', 'ownedspa::', ['https://owned.test/', 'https://owned.test', 'https://owned.test/hours']),
        ('Public Pool', 'publicpool::', ['https://agency.go.kr/pool/north']),
    ])
    first = settings.data_dir.parent / 'first.json'
    second = first.with_name('second.json')
    assert run_policy_propose(settings, out=first, clock=clock)['proposed_approvals'] == 2
    save_targets(settings.data_dir / 'web_targets.json',
                 [dict(t, urls=t['urls'][::-1]) for t in reversed(targets)])
    assert run_policy_propose(settings, out=second, clock=clock)['proposed_approvals'] == 2
    assert first.read_bytes() == second.read_bytes()
    data = json.loads(first.read_text())
    assert [r['reason_code'] for r in data['reviews']] == [
        'official_homepage', 'official_website', 'listing_venue_key', 'listing_venue_key',
        'listing_venue_key', 'third_party_domain', 'unverified_root', 'unverified_root', 'listing_venue_key']
    assert [r['approval_index'] for r in data['reviews']] == [0, 1] + [None] * 7
    for row in data['approvals']:
        assert row['approved_at'] == '' and row['domain_boundary_reviewed'] is False
        row.update(approved_at='2026-11-01', domain_boundary_reviewed=True)
    second.write_text(json.dumps(data))
    with pytest.raises(CollectError, match='promotion_policy_invalid'):
        load_policy(second)


@pytest.mark.parametrize('kind', ['symlink', 'corrupt', 'wal_only'])
def test_proposal_fails_closed_on_unsafe_collector(setup, kind):
    settings, clock = setup
    _proposal_inventory(settings, [_REJECTIONS[0]])
    db = settings.data_dir / 'collector.sqlite3'
    if kind == 'symlink':
        db.symlink_to(settings.active_dir / 'active.sqlite3')
    else:
        db.write_bytes(b'invalid')
        if kind == 'wal_only':
            db.with_name(db.name + '-wal').touch()
    draft = settings.data_dir.parent / 'draft.json'
    assert run_policy_propose(settings, out=draft, clock=clock)['reason'] == 'state_corrupt'
    assert not draft.exists() and not db.with_name(db.name + '-shm').exists()


@pytest.mark.parametrize('case', ['unsafe', 'ambiguous', 'duplicate_owner', 'closed', 'discovery',
                                  'unregistered', 'unsafe_key', 'unsafe_url', 'excluded'])
def test_silent_rejections_override_listing_and_platform(setup, monkeypatch, case):
    settings, clock = setup
    url = 'https://feverup.com/m/637976/en'
    venue = dict(venue_id='sample', venue_key='sampletickets::', name='Sample Tickets',
                 state='active', website=url)
    if case == 'unsafe_key':
        venue['venue_key'] += '[token]'
    if case == 'unsafe_url':
        url += '?token=fixture'
    target = dict(venue, urls=[url], official_urls=[url], domains={'feverup.com'})
    inventory = {'authorization': [target], 'recorded_venues': [venue]}
    if case == 'unsafe':
        inventory['authorization'].append(dict(target, name='Tickets [phone]'))
    elif case == 'ambiguous':
        target['manual_identity_ambiguous'] = True
    elif case == 'duplicate_owner':
        inventory['authorization'].append(dict(target, venue_id='other'))
    elif case == 'closed':
        venue['state'] = 'closed'
    elif case == 'discovery':
        target['official_urls'] = []
    elif case == 'unregistered':
        inventory['recorded_venues'] = []
    elif case == 'excluded':
        target['name'] = 'Runport Tickets'
    monkeypatch.setattr('hanset_active.collect.promotion_ops.current_inventory', lambda *a, **kw: inventory)
    draft = settings.data_dir.parent / 'draft.json'
    assert run_policy_propose(settings, out=draft, clock=clock)['proposed_approvals'] == 0
    assert not draft.exists()


@pytest.mark.parametrize('display,expected', [('Sample Tickets', 'listing_venue_key'), ('Sample [phone]', None)])
def test_duplicate_display_names_cannot_hide_rejections(setup, display, expected):
    settings, clock = setup
    target, = _proposal_inventory(settings, [('Sample Spa', 'sample::', ['https://sample.test/hours'])])
    rows = [target, dict(target, name=display)]
    for i in range(2):
        save_targets(settings.data_dir / 'web_targets.json', rows)
        draft = settings.data_dir.parent / f'draft{i}.json'
        assert run_policy_propose(settings, out=draft, clock=clock)['proposed_approvals'] == 0
        if expected:
            review, = json.loads(draft.read_text())['reviews']
            assert review['reason_code'] == expected and review['venue_name'] == 'Sample Spa'
        else:
            assert not draft.exists()
        rows.reverse()


def test_duplicate_url_safety_check_precedes_platform_review(setup):
    settings, clock = setup
    urls = ['https://feverup.com', 'https://feverup.com/#fragment']
    target, = _proposal_inventory(settings, [('Example Spa', 'example::', urls)])
    draft = settings.data_dir.parent / 'draft.json'
    for order in (urls, urls[::-1]):
        save_targets(settings.data_dir / 'web_targets.json', [dict(target, urls=order)])
        assert run_policy_propose(settings, out=draft, clock=clock)['proposed_approvals'] == 0
        assert not draft.exists()


def test_contaminated_venue_proposals_are_review_only(setup):
    from tests.active_bot.test_collect_policy_audit import _record

    settings, clock = setup
    rows = [
        ('Gangnam Spa', 'gangnam::', ['https://www.discoverseoulpass.com/app/main']),
        ('CrossFit List', 'crossfitlist::', ['https://crossfitlist.com',
                                           'https://www.crossfitlist.com/gyms/around-crossfit']),
        ('Sample Sauna', 'sample::', ['https://elwood5566.net/2011/05/31/sauna']),
        ('Incheon Spa', 'incheon::', ['https://www.visitacity.com/en/incheon/attractions/spasis']),
        ('Tour Spa', 'tourspa::', ['https://www.ktriptips.com/eng/tourspot/703']),
        ('Forest Spa', 'forestspa::', ['https://thesoulofseoul.net/donghae-mureung-health-forest']),
        ('Owned Spa', 'owned::', ['https://owned.test', 'https://owned.test/hours']),
    ]
    targets = _proposal_inventory(settings, rows)
    for target in targets[-3:]:
        _record(settings, target['urls'][-1], target, tag=target['venue_key'])

    def snapshot():
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for folder in (settings.data_dir, settings.active_dir)
                for p in folder.iterdir() if p.is_file()}

    first = settings.data_dir.parent / 'first.json'
    second = first.with_name('second.json')
    before = snapshot()
    assert run_policy_propose(settings, out=first, clock=clock)['proposed_approvals'] == 1
    assert before == snapshot()
    save_targets(settings.data_dir / 'web_targets.json',
                 [dict(t, urls=t['urls'][::-1]) for t in reversed(targets)])
    assert run_policy_propose(settings, out=second, clock=clock)['proposed_approvals'] == 1
    assert first.read_bytes() == second.read_bytes()
    assert 'Weekday' not in first.read_text()
    data = json.loads(first.read_text())
    assert [a['source_url'] for a in data['approvals']] == ['https://owned.test/hours']
    assert data['reviews'][0]['reason_code'] == 'direct_claim_page'
    expected = {url: 'listing_venue_key' if key == 'crossfitlist::' else 'third_party_domain'
                for _, key, urls in rows[:-1] for url in urls}
    expected['https://owned.test'] = 'prefer_claim_page'
    assert {r['source_url']: r['reason_code'] for r in data['reviews'][1:]
            if r['decision'] == 'skipped' and r['approval_index'] is None} == expected
