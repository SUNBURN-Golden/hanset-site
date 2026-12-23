"""Synthetic offline policy and assessment fixtures."""
from contextlib import closing
import json

import pytest

from hanset_active.collect import CollectError, ground, store
from hanset_active.collect.official_review import OfficialReview
from hanset_active.collect.policy_audit import diagnose
from hanset_active.collect.promotion_ops import run_policy_propose
from hanset_active.collect.promotion_policy import load_policy
from hanset_active.collect.targets import source_authorization
from hanset_active.db import connect
from hanset_active.util.urls import registrable_domain
from tests.active_bot.test_collect_plan import fact, save_targets
from tests.active_bot.test_collect_promotion import A, B, C, HOURS, SEEN, add, approval, policy, setup
from tests.active_bot.test_collect_promotion_ops import cli
from tests.active_bot.test_collect_targets import eligible


def inventory(website, *urls, **overrides):
    venue = {'name': 'Sample Spa', 'venue_id': 'sample', 'venue_key': 'sample',
             'state': 'active', 'website': website, **overrides}
    target = {'name': venue['name'], 'venue_id': 'sample', 'venue_key': 'sample',
              'urls': list(urls), 'official_urls': list(urls),
              'domains': {registrable_domain(url) for url in urls}, 'tavily': None}
    return {'recorded_venues': [venue], 'authorization': [target]}, target


@pytest.mark.parametrize('host', [
    'www.airbnb.co.kr', 'travelmyth.com', 'hotels.example', 'booking.com',
    'obud.co', 'saunaasia.com', 'findmynextrace.com', 'hyresult.com',
    'hyroxbenelux.com', 'roxskin.example', 'daangn.com', 'marketplace.example',
    'blog.sample.test', 'news.sample.test', 'spa.chosun.com', 'portal.sample.test',
    'fonts.googleapis.com', 'cdn.sample.test', 'api.sample.test', 'tavily.com',
    'en.wikipedia.org', 'facebook.com', 'www.instagram.com', 'search.naver.com',
    'listing.example', 'medium.com', 'sample.tistory.com', 'pstatic.net',
])
def test_platform_cannot_become_official_by_being_recorded(host):
    url = f'https://{host}/sample'
    data, target = inventory(url, url)
    assert OfficialReview(data).reason(target, url) is None


@pytest.mark.parametrize('website,source,allowed', [
    ('https://sample.test', 'https://www.sample.test/hours', True),
    ('https://sample.test', 'https://book.sample.test/reserve', True),
    ('https://sample.test', 'https://booking.sample.test/booking', True),
    ('https://sample.test', 'https://sample.test/fees.json', False),
    ('https://sample.test', 'https://book.other.test/reserve', False),
    ('https://sample.test', 'https://sample.test/blog/spa', False),
    ('https://sample.test', 'https://sample.test/hours?venue=other', False),
    ('https://chain.test', 'https://chain.test/sample', False),
    ('https://chain.test/en', 'https://chain.test/en/sauna', False),
    ('https://chain.test/en/sample', 'https://chain.test/en/sample/spa', True),
    ('https://chain.test/sample', 'https://chain.test/sample-other', False),
    ('https://chain.test/sample', 'https://chain.test/sample/%2e%2e/wrong', False),
    ('https://chain.test/sample', 'https://chain.test/sample/other', False),
    ('https://shillahotels.com/seoul', 'https://shillahotels.com/danang', False),
    ('https://shillahotels.com/jeju', 'https://shillahotels.com/xian', False),
    ('https://shillahotels.com/jeju', 'https://shillahotels.com/jeju/sauna', True),
    ('https://agency.go.kr/sample', 'https://agency.go.kr/sample/hours', False),
    ('', 'https://sample.test', False),
])
def test_website_and_property_binding(website, source, allowed):
    data, target = inventory(website, source)
    assert bool(OfficialReview(data).reason(target, source)) == allowed


def test_shared_domain_requires_unique_recorded_property_and_safe_identity():
    data, target = inventory('https://sample.test/spa-a', 'https://sample.test/spa-b')
    data['recorded_venues'].append(dict(data['recorded_venues'][0], venue_id='another',
                                        venue_key='another', website='https://sample.test/spa-b'))
    assert OfficialReview(data).reason(target, target['urls'][0]) is None
    for overrides in ({'state': 'closed'}, {'name': '[token]'}, {'name': 'Guide to Sample Spa'}):
        data, target = inventory(A, A, **overrides)
        assert OfficialReview(data).reason(target, A) is None


def test_misrecorded_chain_website_conflicts_with_known_venue_city():
    wrong = 'https://shillahotels.com/danang'
    data, target = inventory(wrong, wrong, name='서울 샘플 호텔')
    assert OfficialReview(data).reason(target, wrong) is None


@pytest.mark.parametrize('name,domains', [
    ('Sample Spa', ['sample.test']),
    ('Sample Spa', []),
    ('Sample Spa', ['sample.test', 'another.test']),
    ('NotSample Spa', ['sample.test']),
    ('Sample Spa [phone]', ['sample.test']),
    ('Sample Spa\nOther', ['sample.test']),
    ('Sample Spa @handle', ['sample.test']),
    ('Sample Spa manager: fixture', ['sample.test']),
])
def test_unregistered_manual_targets_never_produce_drafts(setup, name, domains):
    settings, clock = setup
    connect(settings.active_dir / 'active.sqlite3').close()
    settings.data_dir.mkdir()
    record = {'venue_id': 'sample', 'venue_key': 'sample', 'name': name,
              'official_urls': ['https://sample.test/hours'], 'official_domains': domains}
    (settings.data_dir / 'web_targets.json').write_text(json.dumps({'schema_version': 1, 'targets': [record]}))
    output = settings.data_dir.parent / 'draft.json'
    result = run_policy_propose(settings, out=output, clock=clock)
    assert result['proposed_approvals'] == 0 and not output.exists()


def _record(settings, url, target, *, seen=SEEN, disposition='applied', tag='test', final=None):
    quote = 'Weekday hours 09:00-17:00'
    kept, dropped = ground.ground(quote, [{'field': 'hours', 'value': HOURS, 'quote': quote}], web=True)
    assert kept and not dropped
    kept[0]['rules_version'] = '1.0.0'
    with closing(store.connect(settings.data_dir)) as db:
        store.record(db, kind='web', url=url, text_hash=store.digest(tag), disposition=disposition,
                     claims=kept, venue_id=target['venue_id'], venue_key=target['venue_key'], seen_at=seen,
                     final_url=final or url, domains=target['domains'], hash_version=store.FULL_HASH_VERSION,
                     authorization=source_authorization(target, url, final or url))


def _setup_target(settings, website, *urls):
    settings.data_dir.mkdir()
    with closing(connect(settings.active_dir / 'active.sqlite3')) as db:
        target = eligible(db, 1, website=website)
    target.update(urls=list(urls), official_urls=list(urls),
                  domains={registrable_domain(url) for url in urls})
    save_targets(settings.data_dir / 'web_targets.json', [target])
    return target


def _approval(target, url, **kwargs):
    return approval(url, venue_id=target['venue_id'], venue_key=target['venue_key'],
                    registrable_domain=registrable_domain(url), **kwargs)


def test_public_agency_requires_explicit_matching_facility_and_current_field_evidence(setup):
    settings, clock = setup
    website = 'https://agency.go.kr/pools/north'
    source = website + '/hours'
    other = 'https://agency.go.kr/pools/south/hours'
    target = _setup_target(settings, website, source, other, website)
    output = settings.data_dir.parent / 'draft.json'
    assert run_policy_propose(settings, out=output, clock=clock)['proposed_approvals'] == 0
    _record(settings, source, target, seen='2026-01-01T00:00:00+09:00', tag='stale')
    _record(settings, other, target)
    assert run_policy_propose(settings, out=output, clock=clock)['proposed_approvals'] == 0
    _record(settings, source, target, tag='fresh')
    assert run_policy_propose(settings, out=output, clock=clock)['proposed_approvals'] == 1
    data = json.loads(output.read_text())
    row, = data['approvals']
    assert row['source_url'] == source and row['approved_at'] == ''
    assert row['domain_boundary_reviewed'] is False
    review, = data['reviews']
    assert review['venue_name'] == target['name'] and review['approval_index'] == 0
    assert '공공기관' in review['reason']
    with pytest.raises(CollectError, match='promotion_policy_invalid'):
        load_policy(output)
    assert not (settings.data_dir / 'promotion_policy.json').exists()


@pytest.mark.parametrize('overrides,code', [
    ({'approved_at': ''}, 'approval_date'), ({'approved_at': '2030-01-01'}, 'approval_date'),
    ({'registrable_domain': 'other.test'}, 'domain_boundary'),
    ({'domain_boundary_reviewed': False}, 'domain_boundary'),
    ({'venue_key': ' '}, 'approval_schema'),
])
def test_schema_and_dates_have_safe_audit_codes(setup, overrides, code):
    settings, clock = setup
    path = policy(settings, approval(A, **overrides))
    report = diagnose(settings, policy_path=path, clock=clock, audit_only=True)
    assert report['state'] == 'error' and report['detail'] == code
    assert 'alpha' not in json.dumps(report)


def test_duplicate_keys_duplicate_urls_and_revalidation(setup):
    settings, clock = setup
    path = policy(settings)
    path.write_text('{"schema_version":1,"approvals":[],"approvals":[]}')
    assert diagnose(settings, policy_path=path, clock=clock, audit_only=True)['detail'] == 'duplicate_json_key'
    target = _setup_target(settings, A, A)
    policy(settings, _approval(target, A), _approval(target, A + '/'))
    audit = diagnose(settings, policy_path=path, clock=clock, audit_only=True)
    assert audit['state'] == 'error' and audit['policy']['duplicate_urls'] == 1
    assert audit['policy']['blocked_reasons'] == {'duplicate_source_url': 2}
    policy(settings, _approval(target, A))
    assert diagnose(settings, policy_path=path, clock=clock, audit_only=True)['policy']['current_official_urls'] == 1
    with closing(connect(settings.active_dir / 'active.sqlite3')) as db, db:
        db.execute('UPDATE venues SET website=?', (B,))
    audit = diagnose(settings, policy_path=path, clock=clock, audit_only=True)
    assert audit['policy']['blocked_reasons'] == {'ownership_or_binding_unverified': 1}


def test_direct_evidence_only_no_writes_no_credentials(setup, monkeypatch):
    settings, clock = setup
    target = _setup_target(settings, A, A)
    _record(settings, A, target)
    path = policy(settings, _approval(target, A))

    def unexpected(*args, **kwargs):
        raise AssertionError('credentials accessed')

    monkeypatch.setattr(ground, 'qwen_key', unexpected)
    monkeypatch.setattr(ground, '_datago_key', unexpected)

    def state():
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for parent in (settings.data_dir, settings.active_dir)
                for p in parent.iterdir() if p.is_file()}

    before = state()
    result = diagnose(settings, policy_path=path, clock=clock, testing=True)
    assert result['totals']['current_official'] == result['totals']['internal_facts'] == 1
    assert result['official_review'] == {'current_official': 1}
    assert result['auto_publish_to_site'] is False and result['dry_run']
    assert 'alpha' not in json.dumps(result) and 'Weekday hours' not in json.dumps(result)
    removed = diagnose(settings, clock=clock, testing=True)
    assert removed['warning'] == 'promotion_policy_absent' and removed['totals']['current_official'] == 0
    clock.sleep(91 * 86400)
    stale = diagnose(settings, policy_path=path, clock=clock, testing=True)
    assert stale['totals']['current_official'] == 0
    assert stale['official_review'] == {'official_evidence_requires_review': 1}
    assert state() == before


def test_promotion_pair_vetoes_conflicts_and_model_queue(setup):
    settings, clock = setup
    target = _setup_target(settings, A, A, B, C)
    _record(settings, A, target, tag='rule-pending', disposition='rules_only')
    add(settings, A, venue_id=target['venue_id'], venue_key=target['venue_key'], text_hash='first')
    add(settings, B, venue_id=target['venue_id'], venue_key=target['venue_key'], text_hash='first')
    add(settings, C, venue_id=target['venue_id'], venue_key=target['venue_key'],
        value={**HOURS, 'hours': '09:00-18:00'})
    with closing(store.connect(settings.data_dir)) as db, db:
        add_initial = {'venue_id': 'sample', 'venue_key': 'sample', 'source_type': 'third_party'}
        store.record(db, kind='web', url=A, text_hash=store.digest('unmatched'), disposition='rules_only',
                     claims=[{'field': 'hours', 'value': HOURS, 'quote': 'sample', 'rule_id': 'rule',
                              'rules_version': '1.0.0'}], seen_at=SEEN, **add_initial)
        store.record(db, kind='web', url=A, text_hash=store.digest('unmatched'), disposition='applied',
                     claims=[], seen_at=SEEN, **add_initial)
    result = diagnose(settings, clock=clock, testing=True)
    fields = result['by_field']['hours']
    assert fields['pairs_assessed'] == fields['pairs_rejected'] == 1
    assert fields['pair_vetoes']['same_content_hash'] == 1
    assert fields['conflict_groups'] == 1 and fields['claims_eligible'] == 3
    assert fields['exclusions']['model_confirmation_required'] == result['unconfirmed_rules'] == 2
    assert result['rules_backlog'] == {'awaiting_model': 1, 'completed_mismatch': 1}
    assert result['rules_receipt_status'] == {'rules_only': 1, 'empty_extraction': 1}


def test_same_value_repeats_count_links_separately(setup):
    settings, clock = setup
    target = _setup_target(settings, A, A)
    with closing(connect(settings.active_dir / 'active.sqlite3')) as db:
        fact(db, target, 'hours', now=clock.now(), obs='first')
        clock.sleep(1)
        fact(db, target, 'hours', now=clock.now(), obs='second', current=False)
        fact(db, target, 'hours', now=clock.now(), obs='third', current=False)
        with db:
            db.execute('INSERT INTO confirmations VALUES (?,?,?,?)', ('confirmation', 'first', 'second', SEEN))
    report = diagnose(settings, clock=clock, testing=True)
    assert report['confirmations'] == {'same_value_observations': 2, 'linked': 1, 'unlinked': 1}


def test_cli_dry_run_is_mandatory_and_policy_never_installed(setup):
    settings, _ = setup
    target = _setup_target(settings, A, A)
    path = policy(settings, _approval(target, A))
    for mode in ('audit', 'diagnose'):
        assert cli(settings, 'policy', mode, '--policy', path).returncode == 2
        result = cli(settings, 'policy', mode, '--dry-run', '--policy', path)
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert report['dry_run'] and report['policy']['current_official_urls'] == 1
        assert 'alpha' not in result.stdout
    assert not (settings.data_dir / 'promotion_policy.json').exists()


@pytest.mark.parametrize('host,route,expected', [
    ('chain.test', 'notseoul', False), ('chain.test', 'sample-seoul', True),
    ('agency.go.kr', 'busan/pools/north', False), ('agency.go.kr', 'pools/north', True)])
def test_recorded_property_cannot_override_known_region_conflicts(host, route, expected):
    from hanset_active.collect.official_review import _property_path
    url = f'https://{host}/{route}'
    assert _property_path(url, url + '/hours', {'name': '서울 샘플'}) == expected


def test_historical_fields_keep_separate_groups_in_audit_and_backfill(setup, monkeypatch):
    from hanset_active.collect import promotion
    from hanset_active.collect.promotion_ops import run_backfill

    settings, clock = setup
    connect(settings.active_dir / 'active.sqlite3').close()
    for url in (A, B, C):
        add(settings, url)
    with closing(store.connect(settings.data_dir)) as db, db:
        db.execute("UPDATE claims SET field=CASE WHEN source_url=? THEN 'old_a' ELSE 'old_b' END", (A,))
    normalize = promotion.normalize_value
    monkeypatch.setattr(promotion, 'normalize_value', lambda field, value: normalize('hours', value))
    audit = diagnose(settings, clock=clock, testing=True)['by_field']
    assert audit.keys() == {'other'}
    counts = run_backfill(settings, clock=clock, testing=True)['by_field']['other']
    assert counts['qualifier_groups_assessed'] == counts['value_groups_assessed'] == 2
    assert counts['value_group_rejections'] == {'one_eligible_claim': 1}
    for key in ('pairs_assessed', 'independent_pairs'):
        assert audit['other'][key] == counts[key] == 1
    assert audit['other']['fact_candidates'] == 1


def test_official_review_shared_platforms():
    from hanset_active.collect.official_review import excluded_host
    for host in ('media.gwangjunewsgic.com', 'example-ota.com', 'www.airbnb.com.br', 'cdn.example.org'):
        assert excluded_host(host)
    assert not excluded_host('spa.example.co.kr')
