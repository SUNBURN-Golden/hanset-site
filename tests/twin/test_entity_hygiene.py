from datetime import date

import pytest

from hanset_twin import ontology, stages
from hanset_twin.report import summary
from tests.twin.test_twin import env  # noqa: F401


@pytest.mark.parametrize('host', [
    'discoverseoulpass.com', 'www.crossfitlist.com', 'elwood5566.net', 'visitacity.com',
    'ktriptips.com', 'thesoulofseoul.net', 'writer.substack.com', 'brunch.co.kr',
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
    'example-ota.com', 'sub.airbnb.com.br', 'travelmyth.co.za', 'cdn.example.com',
    'maps.googleapis.com', 'en.wikipedia.org', 'instagram.com', 'gwangjunewsgic.com',
    'hyroxbenelux.com', 'naver.com', 'tavily.com', 'findmynextrace.com',
    'co.kr', 'co.id', 'com.br', 'com.vn', 'co.za', 'com.au', '127.0.0.1', '[::1]',
    'localhost', 'bad..host', 'bad-.example', 'invalid.example:bad', 'file:///tmp',
])
def test_ineligible_brand(host):
    assert ontology.brand_domain(host) is None


def test_normalized_brand():
    assert ontology.brand_domain('https://Spa.Example.Co.Kr./sauna') == 'example.co.kr'
    assert ontology.brand_domain('스파.예시.kr') == '예시.kr'.encode('idna').decode()


def test_resolution_and_repeated_observations(env):
    active, db, run, _ = env
    site = 'https://spa.example.co.kr'
    active.venue('sauna', 'Example Sauna', site)
    active.venue('gym', 'CrossFit Example', site)
    active.venue('box', 'HYROX Example Gym', site)
    active.venue('ko', '크로스핏 예시', site)
    active.venue('list', 'Sauna BEST 3', site)
    active.venue('ota', 'Example Stay', 'https://www.airbnb.co.id/example')
    for day in (1, 2):
        active.doc(site, f'2026-10-0{day}T09:00:00+09:00',
                   [('name', 'CrossFit Example', 'fact', 'CrossFit Example')], 'gym')
        assert run()[1] == 'ok'
        assert db.execute('SELECT count(*) FROM subject_rejections').fetchone()[0] == day
        assert db.execute("""SELECT count(*) FROM candidates WHERE verdict='rejected'
            AND verdict_reason='not_sauna' AND branch_id IS NULL""").fetchone()[0] == day
    assert dict(db.execute('SELECT subject_ref,resolution FROM candidate_branches WHERE branch_id IS NULL')) == {
        'active:gym': 'not_sauna', 'active:box': 'not_sauna', 'active:ko': 'not_sauna',
        'active:list': 'not_a_venue', 'active:ota': 'not_a_venue'}
    assert dict(db.execute("SELECT entity_type,kind FROM entities WHERE parent_id IS NULL")) == {
        'venue': 'brand:example.co.kr'}
    assert summary(db, date.today())['entities_by_type']['branch'] == 1
    assert db.execute('SELECT count(*) FROM facts').fetchone()[0] == len(ontology.REQUIRED_SLOTS)


def test_shared_site_never_merges_or_becomes_an_identifier(env):
    active, db, run, _ = env
    url = 'https://example-ota.com/venue'
    active.venue('first', 'Example Spa', url)
    active.venue('second', 'Example Sauna', url)
    assert run()[1] == 'ok'
    assert db.execute("SELECT count(*) FROM entities WHERE entity_type='branch'").fetchone()[0] == 2
    assert {k for k, in db.execute("SELECT kind FROM entities WHERE entity_type='venue'")} == {
        'brand:examplespa', 'brand:examplesauna'}
    assert not db.execute('SELECT 1 FROM external_ids').fetchone()
    assert not db.execute('SELECT 1 FROM quality_issues').fetchone()


def test_mixed_item_rejects_only_invalid_subject(env):
    _, db, _, csv = env
    ctx = stages.Ctx(db, None, csv_path=csv, run_id='test')
    at = ontology.now_iso()
    url = 'https://example-ota.com/page'
    db.execute("INSERT INTO work_items VALUES ('item','active_store',?,?,?,'hash',1,1,?)", (url, url, at, at))
    item = db.execute('SELECT * FROM work_items').fetchone()
    for ref, name in [('gym', 'CrossFit Example'), ('sauna', 'Example Sauna')]:
        db.execute("""INSERT INTO candidate_branches(subject_ref,name,origin,website)
                      VALUES (?,?,'active_store',?)""", (ref, name, url))
        stages._add_candidate(db, item, ref, 'name', name, None, 'source_claim', 'third_party',
                              url, name, {'section': 1}, ref, at)
    stages.entity_resolution(ctx, None)
    stages.evidence_verify(ctx, None)
    stages.state_update(ctx, None)
    assert dict(db.execute('SELECT subject_ref,verdict FROM candidates')) == {'gym': 'rejected', 'sauna': 'accepted'}
    assert tuple(db.execute('SELECT item_id, subject_ref, reason FROM subject_rejections').fetchone()) == (
        'item', 'gym', 'not_sauna')
    assert db.execute("SELECT origin_ref FROM facts WHERE status='source_claim'").fetchone()[0] == 'sauna'


def test_gym_markers_require_business_context():
    for name in ('하이록스 예시 짐', '크로스 핏 예시', 'Example HYROX Box'):
        assert ontology.classify_branch(name) == 'not_sauna'
    for name in ('Example Sauna near CrossFit Example', 'Example Spa near HYROX Example Gym', 'HYROX'):
        assert ontology.classify_branch(name) is None
    assert ontology.classify_branch('HYROX Gym Locations') == 'not_a_venue'


def test_resolved_subject_rechecked_when_active_metadata_changes(env):
    active, db, run, _ = env
    active.venue('example', 'Example', 'https://example.co.kr')
    assert run()[1] == 'ok'
    assert db.execute('SELECT count(*) FROM service_views').fetchone()[0] == 1
    active.db.execute("UPDATE venues SET name_ko='크로스핏 예시' WHERE venue_key='example'")
    active.db.commit()
    assert run()[1] == 'ok'
    assert not db.execute('SELECT 1 FROM service_views').fetchone()
    assert not db.execute('SELECT 1 FROM facts WHERE effective_to IS NULL').fetchone()
    assert summary(db, date.today())['required_slots'] == {'total': 0, 'with_evidence': 0}
    assert not db.execute("SELECT 1 FROM eligible_entities WHERE entity_type='venue'").fetchone()
