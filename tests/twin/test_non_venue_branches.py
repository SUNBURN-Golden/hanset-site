"""Article records and non-sauna branches do not add unverified sauna slots."""
from datetime import date

import pytest

from hanset_twin import ontology as onto
from hanset_twin.cli import main as cli_main
from hanset_twin.report import summary
from tests.twin.test_twin import env  # noqa: F401


ARTICLE = '2021 Atlanta spa shootings - Wikipedia'
WIKI = 'https://en.wikipedia.org/wiki/2021_Atlanta_spa_shootings'


def test_classify_branch_preserves_real_saunas():
    for name in ('Spa Lei', 'The Shilla Jeju', 'Sisu House', 'Termeden (Icheon)',
                 'Riverside Spa Land', 'Park Hyatt Busan', 'Best Western Hotel'):
        assert onto.classify_branch(name, 'https://spa.example') is None, name
    for name in ('CrossFit Grove 군자', 'CrossFit Hannam', 'CrossFit Super Sapiens 크로스핏 슈퍼사피엔스'):
        assert onto.classify_branch(name, 'https://gym.example') == 'not_sauna', name


@pytest.mark.parametrize('name,website', [
    (ARTICLE, None),
    ('서울 스파는 어디? 추억의 서울 사우나 추천 3! 여의도 사우나 등', None),
    ('서울 찜질방 추천 BEST 3, 추위를 녹이는 겨울 이색 데이트 장소', None),
    ('사우나 추천', None),
    ('Sauna BEST 3', None),
    ('서울 스파는 어디? 주말 특집', None),
    ('서울 스파 세 곳! 주말 특집', None),
    ('Spa Page', WIKI),
])
def test_classify_article_branches(name, website):
    assert onto.classify_branch(name, website) == 'not_a_venue'


@pytest.mark.parametrize('name,website', [
    ('Seoul: aluguel por temporada com sauna', 'https://www.airbnb.com.br/example/stays/sauna'),
    ('Example Stay', 'https://www.travelmyth.pt/Example/Hoteis/spa'),
    ('Hotels with Spa in Example', None),
    ('HYROX Example 2026: schedule, venue map and live tracking', None),
    ('Example Spa Review: An Elevated Visit', None),
    ('Example Sauna Tickets [2026] - Promos', None),
    ('홈', None),
])
def test_listing_pages_are_not_venues(name, website):
    assert onto.classify_branch(name, website) == 'not_a_venue'


def test_listing_markers_keep_real_branches():
    for name in ('Hotel Example Busan', 'Example Spa Hotel', 'HYROX', 'Example Hot Spring'):
        assert onto.classify_branch(name, 'https://spa.example') is None, name


@pytest.mark.parametrize('name,website', [
    ('강남 프리미엄 스파', 'https://www.discoverseoulpass.com/app/main'),
    ('Spa Page', 'https://english.visitseoul.net/spa'),
    ('VOC Spa', 'https://www.klook.com/activity/1'),
])
def test_portal_website_alone_never_closes_a_branch(name, website):
    # Real venues are often imported with a directory/portal URL; that alone is not evidence.
    assert onto.classify_branch(name, website) is None


def test_crossfit_affiliate_listing_is_not_sauna_not_article():
    assert onto.classify_branch('CrossFit Hannam', 'https://www.crossfit.com/affiliate/123') == 'not_sauna'


def test_daemon_seeds_required_slots_only_for_saunas(env):
    a, twin, run, _ = env
    a.venue('article', '서울 찜질방 추천 BEST 3, 추위를 녹이는 겨울 이색 데이트 장소', '')
    a.db.execute("UPDATE venues SET state='closed' WHERE venue_key='article'")
    a.db.commit()
    a.venue('gym', 'CrossFit Hannam', 'https://gym.example')
    a.venue('sauna', 'Spa Lei', 'https://spa.example')

    assert run()[1] == 'ok'
    rows = twin.execute("""SELECT b.name, count(*) FROM facts f JOIN entities s USING(entity_id)
        JOIN entities b ON b.entity_id=s.parent_id WHERE f.status='unverified' GROUP BY b.name""").fetchall()
    assert [tuple(r) for r in rows] == [('Spa Lei', len(onto.REQUIRED_SLOTS))]
    report = summary(twin, date(2026, 11, 30))
    assert report['non_venue_branches'] == {
        'count': 1, 'names': ['서울 찜질방 추천 BEST 3, 추위를 녹이는 겨울 이색 데이트 장소'],
    }
    assert report['q1_excluded_branches'] == ['CrossFit Hannam']
    assert report['q1']['branches'] == 1


def test_official_directory_homepage_can_be_venue_source_metadata(env):
    a, twin, run, _ = env
    name = 'Woori Yuhwang Spa (Prazen Spa)'
    a.venue('sauna', name, 'https://english.visitseoul.net')
    a.doc('https://english.visitseoul.net/entertainment/prazen', '2026-10-01T09:00:00+09:00',
          [('name', name, 'fact', name)], 'sauna', 'official_directory')
    assert run()[1] == 'ok'
    report = summary(twin, date(2026, 11, 30))
    assert report['facts_by_status_open'] == {'source_claim': 1, 'unverified': len(onto.REQUIRED_SLOTS)}
    assert report['non_venue_branches'] == {'count': 0, 'names': []}


@pytest.mark.parametrize('entrypoint', ['daemon', 'reextract'])
def test_legacy_periods_close_without_replaying_article_evidence(env, monkeypatch, entrypoint):
    a, twin, run, csv = env
    a.venue('article', ARTICLE, WIKI)
    a.venue('gym', 'CrossFit Hannam', 'https://gym.example')
    a.venue('sauna', 'Spa Lei', 'https://spa.example')
    at = '2026-10-01T09:00:00+09:00'
    a.doc(WIKI, at, [('name', ARTICLE, 'fact', ARTICLE)], 'article', 'third_party')
    hours = [('hours', {'hours': '06:00-22:00'}, 'fact', '운영시간 06:00-22:00')]
    a.doc('https://article.example/hours', at, hours, 'article')
    a.doc('https://gym.example/hours', at, hours, 'gym')

    with monkeypatch.context() as legacy:
        legacy.setattr(onto, 'classify_branch', lambda *args, **kwargs: None)
        assert run()[1] == 'ok'

    branches = dict(twin.execute("SELECT name, entity_id FROM entities WHERE entity_type='branch'"))
    article_id = branches[ARTICLE]
    facility = onto.ensure_entity(twin, 'facility', article_id, 'sauna')
    child = onto.ensure_entity(twin, 'program', facility, 'program')
    deep_fact, = onto.apply_snapshot(twin, child, 'listing', WIKI, [{
        'value': 'Demo session', 'status': 'source_claim', 'source_type': 'third_party',
        'locator': {'column': 'listing'}, 'origin_ref': 'legacy', 'collected_at': at,
    }], at=at)
    existing = twin.execute("""SELECT f.fact_id, f.status,
        CASE WHEN e.entity_type='branch' THEN e.name WHEN p.entity_type='branch' THEN p.name
             ELSE b.name END AS branch_name
        FROM facts f JOIN entities e USING(entity_id)
        LEFT JOIN entities p ON p.entity_id=e.parent_id
        LEFT JOIN entities b ON b.entity_id=p.parent_id WHERE f.effective_to IS NULL""").fetchall()
    assert {r['status'] for r in existing if r['branch_name'] == ARTICLE} == {'fact', 'source_claim', 'unverified'}
    assert any(r['branch_name'] == 'CrossFit Hannam' and r['status'] == 'fact' for r in existing)

    def update():
        if entrypoint == 'daemon':
            assert run()[1] == 'ok'
        else:
            assert cli_main(['reextract', '--twin-dir', str(csv.parent / 'twin'),
                             '--csv', str(csv), '--snippets', str(csv.with_name('snippets.jsonl')),
                             '--active-db', str(a.path)]) == 0

    update()
    read_periods = lambda: {row['fact_id']: row for row in twin.execute(
        'SELECT fact_id, effective_from, effective_to, closed_reason FROM facts')}
    periods = read_periods()
    assert periods.keys() == {r['fact_id'] for r in existing}
    assert periods[deep_fact]['closed_reason'] == 'not_a_venue'
    for fid, status, name in existing:
        expected = ('not_a_venue' if name == ARTICLE else
                    'not_applicable' if name == 'CrossFit Hannam' and status == 'unverified' else None)
        row = periods[fid]
        assert row['closed_reason'] == expected
        if expected:
            assert row['effective_to'] >= row['effective_from']
        else:
            assert row['effective_to'] is None

    corrections = {tuple(r) for r in twin.execute('SELECT old_fact_id, new_fact_id, kind FROM corrections')}
    assert corrections == {(fid, None, 'evidence_removed') for fid, status, name in existing
                           if name == ARTICLE and status in ('fact', 'source_claim')}
    report = summary(twin, date(2026, 11, 30))
    assert report['closed_periods'] == {
        'not_a_venue': sum(r['branch_name'] == ARTICLE for r in existing),
        'not_applicable': sum(r['branch_name'] == 'CrossFit Hannam' and r['status'] == 'unverified' for r in existing),
    }
    assert report['non_venue_branches'] == {'count': 1, 'names': [ARTICLE]}

    if entrypoint == 'daemon':
        a.doc(WIKI, '2026-10-02T09:00:00+09:00',
              [('name', ARTICLE, 'fact', ARTICLE)], 'article', 'third_party')
    update()
    assert read_periods() == periods
    assert {tuple(r) for r in twin.execute('SELECT old_fact_id, new_fact_id, kind FROM corrections')} == corrections
