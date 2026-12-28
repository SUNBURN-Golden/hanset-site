"""Synthetic offline policy and assessment fixtures."""
from contextlib import closing
import json

import pytest

from hanset_active.collect import CollectError, ground, store
from hanset_active.collect.official_review import OfficialReview
from hanset_active.collect.policy_audit import diagnose
from hanset_active.collect.promotion_ops import _proposal_rows, run_policy_propose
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
    'feverup.com', 'www.feverup.com', 'm.feverup.com', 'hotelincn.com', 'interpark.com',
    'interparktriple.com', 'ticket.interpark.com', 'tickets.interpark.com', 'booking.com',
    'agoda.com', 'trip.com', 'klook.com', 'kkday.com', 'expedia.com', 'expedia.co.kr',
    'hotels.com', 'yanolja.com', 'yanolja.co.kr', 'goodchoice.kr', 'yeogi.com', 'tmon.co.kr',
    'wemakeprice.com', 'tripadvisor.com', 'tripadvisor.co.kr', 'www.tripadvisor.co.kr',
    'tripadvisor.co.uk', 'www.tripadvisor.co.uk', 'travelmyth.com', 'yelp.com', 'trivago.com',
    'kayak.com', 'airbnb.com', 'airbnb.co.kr', 'booking.naver.com', 'BOOKING.NAVER.COM.',
    'place.naver.com', 'm.place.naver.com', 'map.naver.com', 'naver.me', 'map.kakao.com',
    'place.map.kakao.com', 'kko.to', 'maps.google.com', 'maps.google.co.kr', 'google.com',
    'google.co.kr', 'goo.gl', 'maps.app.goo.gl', 'g.page', 'openstreetmap.org', 'FEVERUP.COM.',
    'www.airbnb.co.kr', 'hotels.example',
    'obud.co', 'saunaasia.com', 'findmynextrace.com', 'hyresult.com',
    'hyroxbenelux.com', 'roxskin.example', 'daangn.com', 'marketplace.example',
    'blog.sample.test', 'news.sample.test', 'spa.chosun.com', 'portal.sample.test',
    'fonts.googleapis.com', 'cdn.sample.test', 'api.sample.test', 'tavily.com',
    'en.wikipedia.org', 'facebook.com', 'www.instagram.com', 'search.naver.com',
    'listing.example', 'medium.com', 'sample.tistory.com', 'pstatic.net',
    'm.nomadotravel.app', 'lemon8-app.com', 'en.creatrip.co.kr', 'mytravelnotes.com',
])
def test_platform_cannot_become_official_by_being_recorded(host):
    from hanset_active.collect.shared_hosts import excluded_host
    assert excluded_host(host)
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


def test_registered_manual_binding_has_one_indexed_review_for_duplicate_urls(monkeypatch):
    url = 'https://sample.test/hours'
    data, target = inventory(url, url, url)
    review = OfficialReview(data, proposal=True)
    # Manual bindings currently arise only in audits. Exercise the decision
    # contract independently of the registration gate above.
    monkeypatch.setattr(review, '_binding', lambda target, url: 'manual')
    approvals, reviews = _proposal_rows(review, [target])
    assert len(approvals) == 1 and approvals[0]['source_url'] == url
    row, = reviews
    assert row['decision'] == 'proposed' and row['approval_index'] == 0
    assert row['reason_code'] == 'official_manual' and row['reason']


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
    assert result['rules_backlog_legacy'] == {'awaiting_model': 1, 'completed_mismatch': 1}
    # Neither synthetic receipt has a default-scope grant.
    assert result['rules_backlog'] == {'review_required': 2}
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


@pytest.mark.parametrize('host', ['booking.sample.test', 'myfeverup.test', 'tripadvisorstudio.test'])
def test_platform_label_boundary(host):
    from hanset_active.collect.shared_hosts import excluded_host
    assert not excluded_host(host)
    url = f'https://{host}/reserve'
    data, target = inventory(url, url)
    assert OfficialReview(data).proposal(target, url).code == 'official_booking'


@pytest.mark.parametrize('name,host,owned', [
    ('Sample Spa', 'samplespa.test', True), ('Sample Spa', 'sample.test/', True),
    ('Sample Spa', 'www.sample.co.kr', True), ('Sample Spa', 'spa.test', False),
    ('Sample Pool', 'pool.test', False), ('Sample Bath', 'bath.test', False),
    ('Sample Wellness', 'wellness.test', False), ('Sample Fitness', 'fitness.test', False),
    ('Wellness Pool', 'wellnesspool.test', False),
    ('Sample Hotel', 'hotel.test', False), ('Sample Sauna', 'sauna.test', False),
    ('Sample Pension', 'pension.test', False), ('Seoul Sample Spa', 'seoul.test', False),
    ('Seoul Spa', 'seoulspa.test', False), ('SeoulSpa', 'seoulspa.test', False),
    ('Example Spa', 'ample.test', False), ('Example Spa', 'unrelated.test', False),
    ('ABC Spa', 'abc.test', False), ('12345 Spa', '12345.test', False),
    ('Sample Spa', 'sam.test', False), ('Sample Spa', 'samplehouse.test', False),
    ('Sample Spa', 'samplecity.test', False), ('SampleCity Spa', 'samplecity.test', False),
    ('샘플 사우나', '샘플.test', True), ('서울스파', '서울스파.test', False),
])
def test_registered_root_needs_distinctive_name(name, host, owned):
    url = 'https://' + host
    data, target = inventory(url, url, name=name, city='SampleCity')
    target['domains'] = {registrable_domain(host.rstrip('/').encode('idna').decode())}
    decision = OfficialReview(data).proposal(target, url)
    assert decision.code == ('official_homepage' if owned else 'unverified_root')


@pytest.mark.parametrize('name', [
    'CrossFitList', 'CrossFit List', 'crossfitlist.com',
    'Goon Sauna Tickets Yongin', 'Nami Island Pig Dream Spa Pension Meeting Room Reserve',
    'Example Spa Ticket', 'Example Spa Ticketing', 'Example Spa Reservations',
    'Example Meeting Room Booking', 'Example Meeting Room Rental', 'Example Meeting Room Package',
    'Example Meeting Rooms Booking', 'Example Meeting Rooms Rental', 'Example Meeting Rooms Package',
    'Example Pension Packages', 'Example Pension Package', 'Example Meeting Room Reserve',
    '예시사우나입장권', '예시펜션회의실예약', '예시회의실대관', '예시펜션패키지', '예시사우나이용권',
    '예시스파예매', '예시티켓', 'Ｅｘａｍｐｌｅ Ｔｉｃｋｅｔｓ',
])
@pytest.mark.parametrize('field', ['venue_key', 'display', 'name_ko'])
def test_listing_identity_before_platform(name, field):
    url = 'https://feverup.com/m/637976/en'
    data, target = inventory(url, url)
    venue = data['recorded_venues'][0]
    if field == 'venue_key':
        target[field] = venue[field] = name.replace(' ', '').lower() + '::'
    elif field == 'display':
        target['name'] = name
    else:
        venue[field] = name
    assert OfficialReview(data).proposal(target, url).code == 'listing_venue_key'


@pytest.mark.parametrize('name', [
    'CrossFit Seoul', 'Sample Fitness Club', 'Example Pension', 'Example Spa', '예시펜션', '예시호텔사우나',
])
def test_facility_type_alone_is_not_listing(name):
    data, target = inventory(A, A, name=name)
    assert OfficialReview(data).proposal(target, A).code == 'official_website'


@pytest.mark.parametrize('case', [
    'fresh', 'stale', 'future', 'redirect', 'revoked', 'unauthorized', 'other_venue',
    'bad_grounding', 'wrong_authorization', 'unverified_root', 'unrelated_claim',
])
def test_concrete_page_preference_requires_current_binding(setup, case):
    settings, clock = setup
    root = 'https://unrelated.test' if case == 'unverified_root' else 'https://fixture.test'
    hours, fees = root + '/hours', root + '/fees'
    urls = [root, fees, hours] if case != 'unauthorized' else [root]
    target = _setup_target(settings, root, *urls)
    if case == 'unauthorized':
        target['official_urls'] = [root, hours]
    seen = {'stale': '2026-01-01T00:00:00+09:00', 'future': '2027-01-01T00:00:00+09:00'}.get(case, SEEN)
    _record(settings, hours, target, seen=seen, final=fees if case == 'redirect' else None)
    _record(settings, root, target, tag='homepage')
    updates = {
        'revoked': 'UPDATE receipts SET binding_current=0',
        'wrong_authorization': "UPDATE receipts SET authorization_json='{}'",
        'other_venue': "UPDATE claims SET venue_id='other'",
        'bad_grounding': "UPDATE claims SET locator_json='{}'",
        'unrelated_claim': "UPDATE claims SET venue_key='other'",
    }
    if case in updates:
        with closing(store.connect(settings.data_dir)) as db, db:
            db.execute(updates[case])

    def snapshot():
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for folder in (settings.data_dir, settings.active_dir)
                for p in folder.iterdir() if p.is_file()}

    before = snapshot()
    output = settings.data_dir.parent / 'draft.json'
    result = run_policy_propose(settings, out=output, clock=clock)
    assert result['state'] == 'ok'
    assert before == snapshot()
    data = json.loads(output.read_text())
    assert 'Weekday' not in output.read_text()
    expected = sorted(urls)
    if case in ('fresh', 'unverified_root'):
        expected.remove(root)
        assert [row['reason_code'] for row in data['reviews']] == [
            'official_website', 'direct_claim_page',
            'prefer_claim_page' if case == 'fresh' else 'unverified_root']
    assert [row['source_url'] for row in data['approvals']] == expected
    assert [r['approval_index'] for r in data['reviews'] if r['decision'] == 'proposed'] == list(range(len(expected)))


def test_claim_order_and_multiple_concrete_pages(setup, monkeypatch):
    settings, clock = setup
    root = 'https://fixture.test'
    hours, booking = root + '/hours', root + '/reserve'
    target = _setup_target(settings, root, root, hours, booking)
    for url in (hours, booking):
        _record(settings, url, target, tag=url)
    first = settings.data_dir.parent / 'draft.json'
    second = first.with_name('reordered.json')
    assert run_policy_propose(settings, out=first, clock=clock)['proposed_approvals'] == 2
    read = store.read_claims
    monkeypatch.setattr(store, 'read_claims', lambda db: read(db)[::-1])
    assert run_policy_propose(settings, out=second, clock=clock)['proposed_approvals'] == 2
    assert first.read_bytes() == second.read_bytes()
    data = json.loads(first.read_text())
    assert [r['source_url'] for r in data['approvals']] == [hours, booking]
    assert [r['reason_code'] for r in data['reviews']] == [
        'direct_claim_page', 'direct_claim_page', 'prefer_claim_page']


@pytest.mark.parametrize('domain', [
    'discoverseoulpass.com', 'crossfitlist.com', 'elwood5566.net', 'visitacity.com',
    'ktriptips.com', 'thesoulofseoul.net', 'tistory.com', 'medium.com', 'tumblr.com',
    'substack.com', 'brunch.co.kr', 'wordpress.com', 'blogspot.com',
])
def test_third_party_domain_boundaries(domain):
    from hanset_active.collect.shared_hosts import excluded_host
    assert excluded_host(domain)
    assert excluded_host('Venue.' + domain.upper() + '.')


@pytest.mark.parametrize('domain', [
    'crossfitlistclub.com', 'samplemedium.com', 'visitacityspa.com', 'skyland77.com',
    'anookulsan.com', 'jade-jeju.com',
])
def test_similar_or_unlisted_domain_still_requires_binding(domain):
    url = f'https://{domain}/ko/facilities/sauna'
    data, target = inventory(url, url)
    assert OfficialReview(data).proposal(target, url).code == 'official_website'
    data['recorded_venues'][0]['website'] = 'https://other.test'
    assert not OfficialReview(data).proposal(target, url).eligible


@pytest.mark.parametrize('path', [
    '/blog/seoul-sauna-review', '/2026/12/25/seoul-sauna', '/articles/best-saunas-in-seoul',
    '/directory/gyms/seoul/example', '/listing/12345', '/travel-guide/seoul/top-10-spas',
    '/en/Top-10-Spas', '/seoul-sauna-review.html', '/best-saunas-in-seoul',
])
def test_editorial_path_cannot_bind_candidate_or_derived_urls(path):
    root = 'https://sample.test'
    article = root + path
    data, target = inventory(article, article, root, root + '/fees')
    review = OfficialReview(data, proposal=True)
    for url in target['official_urls']:
        assert review.proposal(target, url).code == 'third_party_domain'
    data, target = inventory(root, article)
    assert OfficialReview(data).proposal(target, article).code == 'third_party_domain'


def test_proposal_path_filter_does_not_change_audit_binding():
    site = 'https://chain.test/en/sample-hotel'
    spa = site + '/spa'
    data, target = inventory(site, spa)
    assert OfficialReview(data).proposal(target, spa).code == 'official_property'
    article = 'https://sample.test/articles/example'
    data, target = inventory(article, article)
    assert OfficialReview(data).reason(target, article)


@pytest.mark.parametrize('detail', ['https://other.test/hours', 'https://fixture.test/posts/sauna'])
def test_rejected_direct_claim_preserves_homepage(setup, detail):
    settings, clock = setup
    root = 'https://fixture.test'
    target = _setup_target(settings, root, root, detail)
    _record(settings, detail, target)
    output = settings.data_dir.parent / 'draft.json'
    assert run_policy_propose(settings, out=output, clock=clock)['proposed_approvals'] == 1
    data = json.loads(output.read_text())
    assert [a['source_url'] for a in data['approvals']] == [root]
    assert data['reviews'][0]['reason_code'] == 'official_homepage'


def test_registered_article_cannot_authorize_sibling_with_evidence(setup):
    settings, clock = setup
    root = 'https://fixture.test'
    detail = root + '/hours'
    target = _setup_target(settings, root + '/articles/example', root, detail)
    _record(settings, detail, target)
    output = settings.data_dir.parent / 'draft.json'
    assert run_policy_propose(settings, out=output, clock=clock)['proposed_approvals'] == 0
    reviews = json.loads(output.read_text())['reviews']
    assert {root, detail} <= {r['source_url'] for r in reviews}
    assert all(r['reason_code'] == 'third_party_domain' for r in reviews)
