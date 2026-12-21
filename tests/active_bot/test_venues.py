import json

import pytest

from hanset_active.db import deterministic_id
from hanset_active.venues import (seed, is_article_title, is_listing_url, is_new, upsert_venue, apply_observation,
                                  normalize_name)
from hanset_active.labeling import store_observation
from hanset_active.extract.fields import extract

def test_seed_freeze(bot):
    db=bot.db
    sid=seed(db,[{'name':'Known Sauna','website':'https://known.example'}])
    assert sid==seed(db,[{'name':'Other','website':'https://other.example'}])
    assert not is_new(db,'Known Sauna','https://new.example')
    assert not is_new(db,'Different','https://known.example')
    assert is_new(db,'Other','https://other.example')
    seed(db,[{'name':'Other','website':'https://other.example'}],refreeze=True,clock=bot.clock)
    assert not is_new(db,'Other','https://other.example')
    assert is_new(db,'Known Sauna','https://known.example')

def test_empty_seed_freeze(bot):
    assert seed(bot.db)==seed(bot.db,[{'name':'Late Sauna'}])
    assert is_new(bot.db,'Late Sauna')


@pytest.mark.parametrize('name', [
    'Seed Spa A 추천', 'Seed Spa A ＢＥＳＴ', 'Seed Spa A top １０', 'Seed Spa A 어디',
    'Seed Spa A 총정리', 'Seed Spa A 후기', 'Seed Spa A？', 'Seed Spa A!',
    '  ３ 곳 Seed Spa A', '5선 Box B', 'Seed Spa A ' * 4 + '후기',
    'Seed Spa A shootings - Wikipedia', 'Seed Spa A - 나무위키', 'Box B 2026 - Results & Rankings',
    'Seed Spa A Tickets [2026] - Promos', '4 Example Hotels with a Sauna - Book at Example',
    'Example Vacation Rentals with a Sauna', 'Seed Spa A Review: An Elevated Visit',
])
def test_article_title_rejected_before_venue_alias_or_seed_writes(bot, name):
    db = bot.db
    site = 'https://example.test/visit'
    assert is_article_title(name)
    assert upsert_venue(db, 'Seed Spa A', website=site)
    assert upsert_venue(db, 'Box B')
    before = list(db.iterdump())
    assert upsert_venue(db, name, website=site) is None
    assert upsert_venue(db, name) is None
    assert list(db.iterdump()) == before
    seed(db, [{'name': name, 'website': site}, {'name': 'Box B'}])
    assert [row['name'] for row in db.execute('SELECT name FROM seed_venues')] == ['Box B']
    assert db.execute('SELECT count(*) FROM seed_domains').fetchone()[0] == 0


@pytest.mark.parametrize('name', ['Seed Spa A', 'Box B', 'Seed Spa A Wellness and Recreation Center',
                                 'Bestwood Sauna', 'Top Floor Sauna', '24 Hours Spa',
                                 'Example Hotel Daegu', 'Results Fitness', 'Example Spa Land'])
def test_venue_name_without_article_markers_is_kept(bot, name):
    assert not is_article_title(name)
    assert upsert_venue(bot.db, name)

def test_identity_and_review(bot):
    a=upsert_venue(bot.db,'Silver Sauna',website='https://silver.example',city='Seoul')
    assert a==upsert_venue(bot.db,'Silver Sauna',website='https://else.example',city='Seoul')
    assert a==upsert_venue(bot.db,'Other name',website='https://silver.example',city='Seoul')
    b=upsert_venue(bot.db,'Silver Sauna East',website='https://east.example',city='Busan')
    assert b!=a
    assert bot.db.execute("SELECT count(*) FROM review_queue WHERE kind='possible_duplicate'").fetchone()[0]==1

def test_history_noop(bot):
    db=bot.db;vid=upsert_venue(db,'Silver Sauna',website='https://silver.example')
    key=db.execute('SELECT venue_key FROM venues').fetchone()[0]
    def observe(price):
        return store_observation(db,key,extract(f'Day pass {price} KRW')[0],source_url='https://silver.example/price',source_type='own_site',clock=bot.clock)
    a=observe(25000);first=apply_observation(db,vid,a,clock=bot.clock)
    assert apply_observation(db,vid,a,clock=bot.clock)==first
    bot.clock.sleep(60);b=observe(27000)
    apply_observation(db,vid,b,clock=bot.clock);apply_observation(db,vid,b,clock=bot.clock)
    rows=db.execute('SELECT * FROM venue_fields ORDER BY valid_from').fetchall()
    assert len(rows)==2 and rows[0]['valid_to'] and rows[1]['valid_to'] is None
    change=db.execute('SELECT * FROM field_changes').fetchone()
    assert json.loads(change['old_value'])['amount']==25000
    assert json.loads(change['new_value'])['amount']==27000
    assert db.execute('SELECT count(*) FROM field_changes').fetchone()[0]==1

def test_replaying_old_observation_preserves_new_current(bot):
    db=bot.db;vid=upsert_venue(db,'Silver Sauna',website='https://silver.example')
    key=db.execute('SELECT venue_key FROM venues').fetchone()[0]
    old=store_observation(db,key,extract('Day pass 25000 KRW')[0],source_url='https://silver.example/old',source_type='own_site',clock=bot.clock)
    first=apply_observation(db,vid,old,clock=bot.clock)
    bot.clock.sleep(60)
    new=store_observation(db,key,extract('Day pass 27000 KRW')[0],source_url='https://silver.example/new',source_type='own_site',clock=bot.clock)
    current=apply_observation(db,vid,new,clock=bot.clock)
    assert apply_observation(db,vid,old,clock=bot.clock)==first
    assert db.execute('SELECT vf_id FROM venue_fields WHERE valid_to IS NULL').fetchone()[0]==current
    assert db.execute('SELECT count(*) FROM field_changes').fetchone()[0]==1


LISTING_TITLES = [
    'Example Holiday Rentals with a Sauna', 'Hotels with Spa in Example City', 'Hoteles con Spa en Example',
    'Hotel con Spa a Example', 'Hôtels avec spa à Example', 'Hotéis com spa em Example', 'Hotele spa w Example',
    '20 Chic Spa Hotels near Example. Complete Guide 2026', 'Jimjilbang ở Example: Hướng dẫn spa',
    'HYROX Example 2027: May 13-16', 'HYROX Competitions in Example 2026 — Calendar & Registration',
    'Example Race: Date & Tickets', 'HYROX Tickets Info: Cost & More', 'FAQ HYROX', 'About us', '홈',
    'HYROX World Championships', 'EXAMPLE - athletes, results and race analytics', 'HYROX Gym Locations in Example',
    'Box Gyms in Example', 'Getting Familiar with Box B: An Interview with the Head Coach',
    'Example Charcoal Sauna 1 Day Tour - from Example', 'Example Sauna in Example, Georgia - Ask AI',
    '이런 사우나 처음이야"... 예시 사우나', 'Jjimjilbang (Korean Dry Spa)', 'Jjimjilbang (Spa) in Example',
    'Offerte Imperdibili per Example Spa',
]


@pytest.mark.parametrize('name', LISTING_TITLES)
def test_listing_page_titles_are_not_venues(bot, name):
    assert is_article_title(name)
    assert upsert_venue(bot.db, name, website='https://example.test/x') is None


@pytest.mark.parametrize('name', ['Hotel Example Busan', 'Example Spa Hotel', 'Calendula Sauna', 'Homeplus Sauna',
                                  'Example Home Spa', 'HYROX', 'Example Hot Spring', 'Guidepost Spa',
                                  'Example Spa (Prazen Spa)', 'Hotel Example Daegu'])
def test_listing_markers_keep_real_venue_names(bot, name):
    assert not is_article_title(name)
    assert upsert_venue(bot.db, name)


@pytest.mark.parametrize('url,expected', [
    ('https://www.airbnb.de/example-city/stays/sauna', True), ('https://xh.airbnb.co.za/x/stays/sauna', True),
    ('https://www.airbnb.com.br/x', True), ('https://www.travelmyth.pt/Example/Hoteis/spa', True),
    ('www.travelmyth.com/Example/Hotels/spa', True), ('https://airbnbsauna.example', False),
    ('https://spa.example/airbnb', False), ('', False), (None, False),
])
def test_listing_url(url, expected):
    assert is_listing_url(url) is expected


def test_listing_site_page_is_never_a_venue(bot):
    assert upsert_venue(bot.db, 'Example Sauna Stay', website='https://www.airbnb.example.travelmyth.com/x') is None
    assert upsert_venue(bot.db, 'Example Sauna Stay', website='https://www.airbnb.fr/x/stays/sauna') is None
    assert upsert_venue(bot.db, 'Example Sauna Stay', website='https://sauna.example')


def test_repeat_observation_confirms_original_version(bot):
    db = bot.db
    venue = upsert_venue(db, 'Sample Sauna', website='https://sample.test')
    other = upsert_venue(db, 'Other Sauna')
    key = db.execute('SELECT venue_key FROM venues WHERE venue_id=?', (venue,)).fetchone()[0]

    def observe(path, price=25000, source_type='own_site'):
        return store_observation(db, key, extract(f'Day pass {price} KRW')[0],
                                 source_url='https://sample.test/' + path, source_type=source_type,
                                 clock=bot.clock)

    original = observe('price')
    version = apply_observation(db, venue, original, clock=bot.clock)
    bot.clock.sleep(60)
    repeat = observe('price-detail')
    third_party = observe('review', source_type='third_party')
    observed_at = db.execute('SELECT observed_at FROM observations WHERE obs_id=?', (repeat,)).fetchone()[0]
    bot.clock.sleep(60)
    with pytest.raises(ValueError, match='belongs to another venue'):
        apply_observation(db, other, repeat, clock=bot.clock)
    for observation in (repeat, original, repeat):
        assert apply_observation(db, venue, observation, clock=bot.clock) == version
    assert apply_observation(db, venue, third_party, clock=bot.clock) is None
    assert db.execute('SELECT count(*) FROM venue_fields').fetchone()[0] == 1
    assert db.execute('SELECT count(*) FROM field_changes').fetchone()[0] == 0
    confirmations = [tuple(row) for row in db.execute('SELECT * FROM confirmations')]
    assert confirmations == [(deterministic_id('confirmation', version, repeat), version, repeat, observed_at)]

    changed = apply_observation(db, venue, observe('price', 27000), clock=bot.clock)
    assert changed != version
    assert apply_observation(db, venue, repeat, clock=bot.clock) == version
    assert db.execute('SELECT vf_id FROM venue_fields WHERE valid_to IS NULL').fetchone()[0] == changed
    assert db.execute('SELECT count(*) FROM venue_fields').fetchone()[0] == 2
    assert db.execute('SELECT count(*) FROM field_changes').fetchone()[0] == 1
    assert [tuple(row) for row in db.execute('SELECT * FROM confirmations')] == confirmations
