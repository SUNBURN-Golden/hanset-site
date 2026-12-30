"""Evidence boundaries: no venue-level status upgrade, invented facilities or badges."""
from copy import deepcopy
import datetime as dt
from html import unescape
import json
from pathlib import Path
import re
from shutil import copyfile
import sys
import xml.etree.ElementTree as ET

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'site'))
import build_site as B


@pytest.fixture(scope='module')
def venues():
    rows, *_ = B.load(dt.date(2026, 11, 3))
    return {v['slug']: v for v in rows}


@pytest.mark.parametrize('value,status', [
    ('Dry sauna and cold bath 12°C', 'fact'),
    ('Dry sauna not confirmed', 'unverified'),
    ('Dry sauna — unverified clue', 'unverified'),
    ('Dry sauna — third-party roundup', 'source_claim'),
    ('Dry sauna — Source claim', 'source_claim'),
    ('Dry sauna — venue reply, 2026-10-18', 'source_claim'),
    ('Unconfirmed', 'unverified'),
])
def test_status_depends_on_each_fact(venues, value, status):
    v = deepcopy(venues['orakai-cheonggyesan'])
    v['status'] = 'verified'
    assert B.evidence_status(v, value) == status
    note = B.fact_provenance(v, value, dt.date(2026, 11, 3))
    assert {'fact': 'Official source', 'unverified': 'Unconfirmed', 'source_claim': 'Source claim'}[status] in note
    if status != 'fact':
        assert 'Official source' not in note
        assert 'href=' not in note


@pytest.mark.parametrize('value', ['', B.UNKNOWN, B.UNKNOWN + ' (temperature)', 'pending', 'not confirmed', 'not yet announced'])
def test_unknown_has_no_source_provenance(venues, value):
    assert B.fact_provenance(venues['orakai-cheonggyesan'], value, dt.date(2026, 11, 3)) == ''


@pytest.mark.parametrize('confidence,expected', [
    ('verified', 'fact'),
    ('high (official page read)', 'fact'),
    ('partial', 'source_claim'),
    ('unverified', 'source_claim'),
    ('', 'source_claim'),
    ('high', 'source_claim'),
    ('high (not official)', 'source_claim'),
    ('high (public licence record only; venue official page unreachable)', 'source_claim'),
    ('high (third-party roundup; official page unavailable)', 'source_claim'),
])
@pytest.mark.parametrize('value', ['급냉탕', 'Cold bath 12°C', 'Dry sauna, wet sauna, private sauna'])
def test_verification_metadata_gates_all_amenity_badges(venues, confidence, expected, value):
    v = deepcopy(venues['orakai-cheonggyesan'])
    v['status'] = 'verified'
    v['confidence'] = confidence
    v['facts'] = [('Facilities', value)]
    assert B.evidence_status(v, value) == expected
    assert bool(B.amenity_labels(v)) == (expected == 'fact')
    note = B.fact_provenance(v, value, dt.date(2026, 11, 3))
    assert ('Official source' in note) == (expected == 'fact')
    assert ('href=' in note) == (expected == 'fact')


@pytest.mark.parametrize('status', [None, '', 'partial', 'unverified'])
def test_missing_verification_provenance_does_not_default_to_fact(venues, status):
    v = deepcopy(venues['orakai-cheonggyesan'])
    del v['confidence']
    if status is None:
        del v['status']
    else:
        v['status'] = status
    v['facts'] = [('Facilities', '급냉탕')]
    assert B.evidence_status(v, '급냉탕') == 'source_claim'
    assert B.amenity_labels(v) == []
    v['source'] = ''
    assert B.evidence_status(v, '급냉탕') == 'unverified'
    assert 'href=' not in B.fact_provenance(v, '급냉탕', dt.date(2026, 11, 3))


def test_directory_and_roundup_never_gain_official_fact_status(venues):
    for slug in ('basalt-crossfit', 'seian-yeonnam-seoul'):
        v = deepcopy(venues[slug])
        v['status'] = 'verified'
        v['facts'] = [('Facilities', 'Dry sauna, wet sauna, cold bath 10°C, private sauna, showers, parking')]
        assert B.evidence_status(v, v['facts'][0][1]) == 'source_claim'
        assert not B.amenity_labels(v)


@pytest.mark.parametrize('value,expected', [
    ('Dry sauna, wet sauna, cold bath 12°C, private sauna', ['Great cold plunge', 'Dry sauna', 'Wet/Steam', 'Private']),
    ('Dry sauna, wet sauna, cold bath 16°C', ['Dry sauna', 'Wet/Steam']),
    ('Cold bath 10–20°C', []),
    ('Cold bath 10–15°C', ['Great cold plunge']),
    ('Cold bath temperature: 15°C', ['Great cold plunge']),
    ('Sauna 10°C, cold bath 20°C', []),
    ('Sauna 80°C, cold shower 14°C', []),
    ('Cold baths, ice room', []),
    ('급냉탕', ['Great cold plunge']),
    ('No dry sauna or wet sauna', []),
])
def test_sauna_badges_require_specific_positive_evidence(venues, value, expected):
    v = deepcopy(venues['orakai-cheonggyesan'])
    v['facts'] = [('Facilities', value)]
    assert B.amenity_labels(v) == expected
    for suffix in (' — unconfirmed', ' — not confirmed', ' — pending', ' — Source claim', ' — third-party roundup'):
        v['facts'] = [('Facilities', value + suffix)]
        assert B.amenity_labels(v) == []
    v['facts'] = [('Facilities', value)]
    assert B.amenity_badges(v).count('class="badge ') == len(expected)
    assert B.amenity_badges(v, limit=3).count('class="badge ') == min(3, len(expected))


def test_box_badges_distinguish_english_coach_from_english_page(venues):
    v = deepcopy(venues['crossfit-hannam'])
    v['facts'] = [('Facilities', 'Showers and parking'), ('Drop-in', 'Booking available'), ('Language', 'English-speaking coach')]
    assert B.amenity_labels(v) == ['Showers', 'Parking', 'Drop-in OK', 'English coach']
    assert B.amenity_badges(v, limit=3).count('class="badge ') == 3
    assert B.amenity_badges(v).count('class="badge ') == 4
    v['facts'] = [('Language', 'Official English guide'), ('Facilities', 'No showers or parking')]
    assert B.amenity_labels(v) == []


def test_missing_temperature_and_plunge_are_not_inferred_from_cold_shower(venues):
    v = venues['sisu-house']
    rows = dict(dict(B.fact_groups(v, dt.date(2026, 11, 3)))['Facilities & temperatures'])
    assert rows['Cold bath temperature'] == B.UNKNOWN
    assert rows['Cold plunge'] == B.UNKNOWN
    assert 'Great cold plunge' not in B.amenity_labels(v)
    assert B.UNKNOWN in B.fact_lines([('Sauna temperature', B.UNKNOWN)], v, dt.date(2026, 11, 3))


def test_rich_groups_include_original_facilities_and_programs(venues):
    for v in venues.values():
        groups = dict(B.fact_groups(v, dt.date(2026, 11, 3)))
        assert 'Facilities & temperatures' in groups and 'Programs' in groups
        for label, value in v['facts']:
            if label in ('Facilities', 'Equipment (official)'):
                assert (label, value) in groups['Facilities & temperatures']
    holis = venues['holis-training-club']
    assert 'Group session' in B.price_html(holis, dt.date(2026, 11, 3))
    assert 'Day pass ₩30,000' in B.price_html(holis, dt.date(2026, 11, 3))
    assert '₩40,000' in B.price_short(holis)
    assert 'Day pass' not in B.price_short(holis)


TODAY_NOV = dt.date(2026, 11, 3)


@pytest.mark.parametrize('slug', ['holis-training-club', 'heyday-cultures-crossfit'])
def test_english_only_never_grants_access(venues, slug):
    v = venues[slug]
    dec = B.access_decisions(v, TODAY_NOV)
    assert dec['gym_drop_in'].status != 'yes'
    assert dec['sauna_non_guest'].status == 'unknown'
    assert 'data-visitor="1"' not in B.venue_card(v, TODAY_NOV)


@pytest.mark.parametrize('slug', ['paradise-hotel-busan', 'shilla-jeju', 'signiel-busan', 'lotte-hotel-jeju'])
def test_hotel_guests_only_is_a_negative_determination(venues, slug):
    assert B.access_decisions(venues[slug], TODAY_NOV)['sauna_non_guest'].status == 'no'


@pytest.mark.parametrize('slug', ['sisu-house', 'solo-sauna-repo-noryangjin'])
def test_reservation_required_is_conditional(venues, slug):
    dec = B.access_decisions(venues[slug], TODAY_NOV)['sauna_non_guest']
    assert dec.status == 'conditional'
    assert dec.note


@pytest.mark.parametrize('slug', ['grand-josun-busan', 'novotel-ambassador-seoul-gangnam', 'park-hyatt-seoul', 'grand-hyatt-seoul'])
def test_not_confirmed_never_becomes_no(venues, slug):
    assert B.access_decisions(venues[slug], TODAY_NOV)['sauna_non_guest'].status == 'unknown'


def test_positive_access_requires_official_evidence(venues, monkeypatch):
    v = deepcopy(venues['crossfit-hannam'])
    assert B.access_decisions(v, TODAY_NOV)['gym_drop_in'].status == 'yes'
    for suffix in (' (venue reply, 2026-12-03)', ' (operator profile)'):
        monkeypatch.setitem(B.FOREIGNER, v['slug'], dict(
            B.FOREIGNER.get(v['slug'], {}), dropin='Yes. Drop-in rate listed.' + suffix))
        dec = B.access_decisions(v, TODAY_NOV)
        assert dec['gym_drop_in'].status == 'unknown', suffix
        assert 'data-dropin="0"' in B.venue_card(v, TODAY_NOV)


def test_cold_shower_and_warm_cold_bath_are_not_rapid_plunge(venues):
    v = venues['sisu-house']
    assert B.access_decisions(v, TODAY_NOV)['rapid_cold_plunge'].status == 'unknown'
    warm = deepcopy(venues['orakai-cheonggyesan'])
    warm['facts'] = [('Facilities', 'Cold bath 19–22°C')]
    assert B.access_decisions(warm, TODAY_NOV)['rapid_cold_plunge'].status == 'unknown'
    plunge = deepcopy(venues['orakai-cheonggyesan'])
    plunge['facts'] = [('Cold plunge', 'Cold plunge 12°C')]
    assert B.access_decisions(plunge, TODAY_NOV)['rapid_cold_plunge'].status == 'yes'


@pytest.mark.parametrize('slug', ['grand-josun-busan', 'grand-josun-jeju', 'novotel-ambassador-seoul-gangnam', 'shilla-jeju'])
def test_explicit_negative_cold_rows_are_published_as_no(venues, slug):
    assert B.access_decisions(venues[slug], TODAY_NOV)['rapid_cold_plunge'].status == 'no'


def test_no_positive_access_without_official_evidence(venues):
    for v in venues.values():
        for name in ('gym_drop_in', 'sauna_non_guest'):
            fs = B.access_decisions(v, TODAY_NOV)[name]
            if fs.status == 'yes':
                assert B.evidence_status(v, fs.value) == 'fact', (v['slug'], name)
                assert not B.NON_OFFICIAL.search(fs.value)
                assert not B.REPLY_CITATION.search(fs.value)


def test_third_party_price_and_hour_clues_are_redacted_everywhere(venues):
    for v in venues.values():
        for key, value in v['facts']:
            if any(word in value.lower() for word in ('unverified clue', 'third-party', 'blog')) and (
                    key.lower().startswith(('price', 'hours')) or '₩' in value):
                shown = B.display_value(v, key, value)
                assert 'Unconfirmed' in shown and '₩' not in shown
                assert value not in B.fact_lines([(key, value)], v, dt.date(2026, 11, 3))
                assert 'Unconfirmed' in B.fact_provenance(v, shown, dt.date(2026, 11, 3))


def test_warning_prose_survives_but_age_uses_evidence_date(venues):
    v = deepcopy(venues['orakai-cheonggyesan'])
    today = dt.date(2026, 11, 3)
    v['last_verified'] = today - dt.timedelta(days=91)
    v['stale'] = False  # render date takes precedence over a cached load flag
    assert B.OUTDATED in B.fact_provenance(v, 'Dry sauna', today)
    v['last_verified'] = today
    warning = 'Dry sauna (older than 90 days)'
    assert B.OUTDATED not in B.fact_provenance(v, warning, today)
    assert warning in B.fact_lines([('Facilities', warning)], v, today)


@pytest.mark.parametrize('citation', [
    '(venue reply 10/17)',
    '(hotel reply)',
    '— venue reply (inquiry sent 2026-10-18)',
    '(venue reply; inquiry sent 2026-10-18)',
    '(official page, checked 10/17)',
    '(official page, checked date pending)',
    '— official page',
    '(official page, checked 2026-02-30)',
    '(venue reply 2026-01-01 or 2026-10-18)',
    '(official page checked 2026-01-01; checked 2026-10-18)',
    '(official page checked 2026-10-18; checked)',
    '(official page checked 2026-10-18 or 2026-10-3)',
    '(venue reply 2026-02-30)',
])
def test_unknown_or_ambiguous_citation_dates_never_inherit_venue_age(venues, citation):
    v = deepcopy(venues['orakai-cheonggyesan'])
    v['last_verified'] = dt.date(2020, 1, 1)
    value = 'Closed 2026-10-28 ' + citation
    assert B.fact_value_html(('Closed', value), v, dt.date(2026, 11, 3)) == B.UNKNOWN


@pytest.mark.parametrize('date_text', ['2026-10-18', '2026.10.18', 'Oct 18, 2026', 'October 18, 2026'])
@pytest.mark.parametrize('marker', ['(venue reply {date})', '(official page, checked {date})'])
def test_unambiguous_citation_formats_use_only_the_evidence_date(venues, date_text, marker):
    v = deepcopy(venues['orakai-cheonggyesan'])
    v['last_verified'] = dt.date(2026, 1, 1)
    value = 'Closed 2026-10-28 ' + marker.format(date=date_text)
    checked = dt.date(2026, 10, 18)
    for age in (90, 91, 0, -1):
        rendered = B.fact_value_html(('Closed', value), v, checked + dt.timedelta(days=age))
        if age < 0 or 'reply' in marker:
            assert rendered == B.UNKNOWN
        else:
            assert rendered.startswith(B.E(value))
            assert f'Checked {date_text}' in rendered and 'Checked 2026-10-28' not in rendered
            assert (B.OUTDATED in rendered) == (age > 90)
            assert f'href="{B.E(v["source"])}"' in rendered


@pytest.mark.parametrize('value', [
    'Closed 2026-10-28 (inquiry checked 2026-01-01; awaiting official hotel reply)',
    'Closed 2026-10-28 — venue reply; inquiry checked 2026-01-01',
])
def test_inquiry_check_dates_do_not_date_the_evidence(venues, value):
    v = deepcopy(venues['orakai-cheonggyesan'])
    v['last_verified'] = dt.date(2020, 1, 1)
    assert B.fact_value_html(('Closed', value), v, dt.date(2026, 11, 3)) == B.UNKNOWN


def detail_cell(page, label):
    return page.split(f'<th>{label}</th>', 1)[1].split('</tr>', 1)[0]


PARK_NOVEMBER = dict(
    closed='Sauna & spa closed Nov 12, 2026 for maintenance',
    url='https://example.org/park-club/sauna', source='Official page',
    checked='2026-10-18', until='2026-11-12',
)


@pytest.mark.parametrize('slug', ['orakai-cheonggyesan', 'park-hyatt-seoul', 'termeden-icheon'])
def test_closure_restatements_follow_record_expiry(venues, monkeypatch, slug):
    v = deepcopy(venues[slug])
    if slug == 'park-hyatt-seoul':
        monkeypatch.setitem(B.CLOSED_ALL, slug, PARK_NOVEMBER)
        v['facts'] = [('Closed', '2026 maintenance closure: sauna and spa, Thu Nov 12')]
        v['facts_ko'] = [('휴관', '2026년 점검 휴관: 사우나·스파 11월 12일(목)')]
        monkeypatch.setitem(B.FOREIGNER[slug], 'closures',
                            '2026 scheduled maintenance: Sauna & Spa closed Nov 12; Pool & Fitness closed Nov 19.')
    value = dict(v['facts'])['Closed']
    record = B.CLOSED_ALL[slug].copy()
    until = dt.date.fromisoformat(record['until'])
    checklist_value = B.FOREIGNER.get(slug, {}).get('closures')
    if slug == 'orakai-cheonggyesan':
        # Give the record its own check date to distinguish it from the inline one.
        record['checked'] = (until - dt.timedelta(days=91)).isoformat()
        monkeypatch.setitem(B.CLOSED_ALL, slug, record)
    for today in (until, until + dt.timedelta(days=1)):
        site = B.Site(today, True)
        B.build(site, [v], [], today)
        page = site.pages[f'/finder/{slug}/']
        summary = detail_cell(page, 'Closed')
        if today > until:
            assert summary == f'<td>{B.UNKNOWN}</td>'
        elif slug == 'termeden-icheon':
            assert B.E(value) in summary
            assert 'Checked 2026-10-23' in summary and 'Official source · termeden.com' in summary
            assert f'href="{B.E(v["source"])}"' in summary
        else:
            assert B.E(value) in summary
            assert f'Checked {B.dot(B.ymd(record["checked"]))}' in summary
            assert f'href="{B.E(record["url"])}"' in summary and 'Official page · ' in summary
            assert (B.OUTDATED in summary) == (slug == 'orakai-cheonggyesan')
            assert 'Checked 2026-10-18' not in summary
        if slug == 'orakai-cheonggyesan' or slug == 'park-hyatt-seoul':
            checklist = detail_cell(page, 'Regular &amp; temp closures')
            if slug == 'orakai-cheonggyesan' and today == until:
                assert B.E(checklist_value) in checklist
                assert 'Checked 2026.09.14' in checklist and 'Official page · ' in checklist
                assert f'href="{B.E(record["url"])}"' in checklist and B.OUTDATED in checklist
            else:
                assert checklist == '<td class="unk">Not confirmed</td>'
                assert B.E(checklist_value) not in page


@pytest.mark.parametrize('fields', [
    {'checked': None}, {'checked': '2026-11-02'}, {'checked': '2026-02-30'},
    {'source': 'Venue reply'}, {'source': 'Third-party notice'}, {'url': '/sauna'}, {'until': '   '},
])
def test_cited_closure_restatement_cannot_bypass_record_gate(venues, monkeypatch, fields):
    today = dt.date(2026, 11, 1)
    v = venues['orakai-cheonggyesan']
    value = dict(v['facts'])['Closed']
    monkeypatch.setitem(B.CLOSED_ALL, v['slug'], B.CLOSED_ALL[v['slug']] | fields)
    assert B.fact_value_html(('Closed', value), v, today) == B.UNKNOWN


def test_closure_occurrence_dates_resolve_years_in_the_claim_head():
    assert B.closure_occurrence_dates('2026: Thu Nov 12; pool closed Nov 19 (9/1–10/28)'
                                      ' — official page, checked 2025-08-09') == {
        (2026, 11, 12), (2026, 11, 19), (2026, 9, 1), (2026, 10, 28),
    }
    assert B.closure_occurrence_dates('2025.10.23 · October 28, 2026 · Nov 12 (hotel reply 2026-11-01)') == {
        (2025, 10, 23), (2026, 10, 28), (None, 11, 12),
    }
    record = {'closed': 'Maintenance Nov 12, 2026'}
    assert B.closure_record_coverage(record, 'Closed 2027-11-12') is None
    assert B.closure_record_coverage(record, 'Closed 2026-11-13 (official page, checked 2026-11-12)') is None


def numeric_price_part(v, today):
    # The headline number + its own provenance, before the full terms block.
    return B.price_html(v, today).split('<div class="price price-context">')[0]


def test_current_sisu_reply_stays_pending_across_public_surfaces(monkeypatch):
    today = dt.date(2026, 10, 30)
    monkeypatch.setattr(B, 'CLOSED_MONTH', dict(month='2026-11', title='November closed days', items=[
        dict(date='2026-11-03', slugs=['banyan-tree-club-seoul', 'sisu-house']),
    ]))
    venues, events, *_ = B.load(today)
    site = B.Site(today, True)
    B.build(site, venues, events, today)
    detail = site.pages['/finder/sisu-house/']
    card = next(card for card in site.pages['/finder/'].split('</article>') if 'data-slug="sisu-house"' in card)
    assert 'data-price="0"' in card and 'price-short' not in card
    assert '<span class="unk">Price: Not confirmed yet</span>' in detail
    for label in ('Price', 'Hours', 'Closed'):
        assert f'<th>{label}</th><td>Not confirmed yet</td>' in detail
    for label in ('Full admission rates', 'Last entry cutoff', 'Regular & temp closures'):
        assert f'<strong>{B.E(label)}:</strong> Not confirmed yet' in detail
        assert f'<th>{B.E(label)}</th><td class="unk">Not confirmed</td>' in detail
    assert '<th>Closed on</th><td class="unk">Check before you go</td>' in detail
    assert 'Finnish sauna' in detail and 'about 10°C cold shower' in detail
    guide = site.pages['/guides/closed-days-korea/']
    assert 'closed-month' in guide and 'Sisu House' not in guide
    aerial = (B.ROOT / 'static/img/aerial/aerial-sisu-house.svg').read_text(encoding='utf-8')
    for value in ('₩79,000', '₩89,000', '₩109,000', '11:00–21:45', 'every Tuesday'):
        assert value.lower() not in (detail + card + aerial).lower()


def test_official_numeric_price_keeps_provenance_beside_a_reply_discount(venues):
    # paradise's headline ₩55,000 is the official adult rate; only the sibling
    # guest-discount term is a reply. Amount scoping must keep the official hint.
    today = dt.date(2026, 11, 3)
    paradise = venues['paradise-hotel-busan']
    html = B.price_html(paradise, today)
    numeric = numeric_price_part(paradise, today)
    assert '₩55,000' in numeric and 'Official source' in numeric
    assert 'Checked 2026.10.18' in numeric
    assert f'href="{B.E(paradise["source"])}"' in numeric
    card = B.venue_card(paradise, today)
    assert 'data-price="1"' in card and '₩55,000' in card
    assert 'Guest discount rate:</strong> Not confirmed yet' in html
    assert '₩27,500' not in html and 'Venue reply' not in html


def test_operator_profile_price_stays_pending(venues):
    today = dt.date(2026, 11, 3)
    repo = venues['solo-sauna-repo-noryangjin']
    html = B.price_html(repo, today)
    card = B.venue_card(repo, today)
    assert numeric_price_part(repo, today) == ''
    assert 'data-price="0"' in card and '₩45,000' not in card
    assert '₩45,000' not in html and B.UNKNOWN in html
    assert 'Checked' not in html and B.OUTDATED not in html


def test_signiel_guest_price_has_its_own_provenance(venues):
    today = dt.date(2026, 11, 3)
    signiel = venues['signiel-seoul']
    numeric = numeric_price_part(signiel, today)
    assert '₩44,000' in numeric and 'Official source' in numeric
    assert 'Membership rates not listed' in B.price_html(signiel, today)


@pytest.fixture
def stage_price_case(tmp_path, monkeypatch, venues):
    def stage(slug, terms, *, field_evidence=None, **csv_fields):
        venue = venues[slug]
        content = tmp_path / 'content'
        content.mkdir()
        for filename in ('ads.json', 'events.json', 'events_en.json'):
            copyfile(B.ROOT / 'content' / filename, content / filename)
        korean = json.loads((B.ROOT / 'content/venues.json').read_text(encoding='utf-8'))
        if field_evidence is not None:
            korean[venue['name']]['price_hours_evidence'] = field_evidence
        (content / 'venues.json').write_text(json.dumps(korean), encoding='utf-8')
        english = json.loads((B.ROOT / 'content/venues_en.json').read_text(encoding='utf-8'))
        english[slug]['facts'][:len(terms)] = terms
        (content / 'venues_en.json').write_text(json.dumps(english), encoding='utf-8')
        original_read = B.read_csv
        original_load = B.load

        def read_csv(filename):
            rows = original_read(filename)
            if filename == venue['c']['csv'] + '.csv':
                row = next(row for row in rows if row['name'] == venue['name'])
                row.update(csv_fields)
            return rows

        def reload(today):
            with monkeypatch.context() as patch:
                patch.setattr(B, 'ROOT', tmp_path)
                patch.setattr(B, 'read_csv', read_csv)
                return original_load(today)

        return reload

    return stage


@pytest.fixture
def load_price_case(stage_price_case):
    def load(slug, terms, today, **fields):
        reload = stage_price_case(slug, terms, **fields)
        return next(v for v in reload(today)[0] if v['slug'] == slug)

    return load


REVIEWED_AERIALS = {
    ('aerial-termeden', 'termeden-icheon'):
        "Hand-drawn bird's-eye plan of Termeden in Icheon: outdoor infinity pool, forest bath, mountain pool and terme tubs; "
        "indoor pool and spa, hot-spring bathhouse with cold bath and saunas, and the jjimjil spa.",
    ('aerial-spa-haesurang', 'spa-haesurang-busan'):
        "Hand-drawn bird's-eye plan of Spa Haesurang's sauna floor in Busan: dry and wet saunas, warm, hot and cold pools, "
        "event bath, rows of showers (about 80), powder room and 7F open-air bath.",
    ('aerial-heosimcheong', 'heosimcheong-busan'):
        "Hand-drawn bird's-eye plan of the 5th-floor hot-spring baths at Hurshimchung, Busan: longevity, event, celadon, cave, "
        "cold, half-body, salt and open-air baths, mini pool, steam and dry saunas, showers and scrub corner, with jjimjil on 3F.",
    ('aerial-orakai-cheonggyesan', 'orakai-cheonggyesan'):
        "Hand-drawn bird's-eye plan of the basement sauna at Orakai Cheonggyesan Hotel, Seoul: dry and wet saunas, several pools and showers.",
    ('aerial-sisu-house', 'sisu-house'):
        "Hand-drawn bird's-eye plan of Sisu House in Seoul: a one-person private room with Finnish sauna, warm bath, about 10°C cold shower, "
        "ice fountain and changing room, plus the touch-care room and check-in.",
    ('aerial-crossfit-super-sapiens', 'crossfit-super-sapiens'):
        "Hand-drawn bird's-eye plan of CrossFit Super Sapiens in Seoul: 1st-floor training floor with rig and barbells, "
        "2nd-floor accessory area, showers and lockers, 3rd-floor tanning and staff room.",
}
SVG_NS = {'svg': 'http://www.w3.org/2000/svg'}


def test_aerial_assets_survive_withdrawal_of_price_and_trial(tmp_path, monkeypatch, stage_price_case):
    today = dt.date(2026, 11, 3)
    slug = 'crossfit-super-sapiens'
    evidence = {
        'Drop-in': dict(value='₩30,000', source_kind='official_page',
                        source_url='https://example.org/drop-in', checked_on='2026-10-24'),
        'Beginners': dict(value='First trial free (official)', source_kind='official_page',
                          source_url='https://example.org/beginners', checked_on='2026-10-25'),
    }
    reload = stage_price_case(slug, [('Drop-in', '{price}')], field_evidence=evidence, drop_in_price_krw='30000')
    monkeypatch.setattr(B, 'load', reload)

    official, withdrawn = tmp_path / 'official', tmp_path / 'withdrawn'
    monkeypatch.setattr(sys, 'argv', ['build_site.py', '--release', '--today', today.isoformat(), '--out', str(official)])
    B.main()

    content = tmp_path / 'content/venues.json'
    korean = json.loads(content.read_text(encoding='utf-8'))
    fixture = next(v for v in korean.values() if isinstance(v, dict) and v.get('slug') == slug)
    for entry in fixture['price_hours_evidence'].values():
        entry['source_kind'] = 'venue_reply'
    content.write_text(json.dumps(korean), encoding='utf-8')
    monkeypatch.setattr(sys, 'argv', ['build_site.py', '--release', '--today', today.isoformat(), '--out', str(withdrawn)])
    B.main()

    for dist, published in ((official, True), (withdrawn, False)):
        page = (dist / f'finder/{slug}/index.html').read_text(encoding='utf-8')
        finder = (dist / 'finder/index.html').read_text(encoding='utf-8')
        card = next(part for part in finder.split('</article>') if f'data-slug="{slug}"' in part)
        assert f'data-price="{int(published)}"' in card
        prices = page.split('<h3>Price</h3>', 1)[1].split('<h3>', 1)[0]
        programs = page.split('<h3>Programs</h3>', 1)[1].split('<h2>Source notes</h2>', 1)[0]
        for label, glance in (('Drop-in', prices), ('Beginners', programs)):
            entry = evidence[label]
            cell = detail_cell(page, label)
            if published:
                for fragment in (glance, cell):
                    assert entry['value'] in fragment
                    assert f'href="{entry["source_url"]}"' in fragment
                    assert f'Checked {entry["checked_on"].replace("-", ".")}' in fragment
            else:
                assert cell == '<td>Not confirmed yet</td>'
                assert f'<strong>{label}:</strong> Not confirmed yet' in glance or (
                    label == 'Drop-in' and 'Price: Not confirmed yet' in glance)
                assert entry['value'] not in page and entry['source_url'] not in page

        archive = (dist / 'archive/index.html').read_text(encoding='utf-8')
        for (scene, venue), description in REVIEWED_AERIALS.items():
            assets = dist / 'assets/img/aerial'
            svg = ET.parse(assets / f'{scene}.svg')
            assert svg.findtext('svg:desc', namespaces=SVG_NS) == description
            detail = (dist / f'finder/{venue}/index.html').read_text(encoding='utf-8')
            card = archive.split(f'id="aerial-{venue}"', 1)[1].split('</article>', 1)[0]
            drawing = detail.split('<!--aerial-->', 1)[1].split('<!--/aerial-->', 1)[0]
            assert f'href="/archive/#aerial-{venue}"' in drawing
            assert f'href="/finder/{venue}/"' in card
            assert f'href="/assets/img/aerial/{scene}.svg"' in card
            assert f'srcset="/assets/img/aerial/{scene}-mid.webp"' in card
            for fragment in (card, drawing):
                assert f'src="/assets/img/aerial/{scene}-thumb.webp"' in fragment
                alt = re.findall(r'<img [^>]*\balt="([^"]*)"', fragment)
                assert [unescape(value) for value in alt] == [description]

    filenames = {scene + suffix for scene, _ in REVIEWED_AERIALS for suffix in ('.svg', '-mid.webp', '-thumb.webp')}
    repo_assets = B.ROOT / 'static/img/aerial'
    official_assets = official / 'assets/img/aerial'
    withdrawn_assets = withdrawn / 'assets/img/aerial'
    for assets in (repo_assets, official_assets, withdrawn_assets):
        assert {path.name for path in assets.iterdir()} == filenames
    for name in sorted(filenames):
        assert (official_assets / name).read_bytes() == (withdrawn_assets / name).read_bytes() == (repo_assets / name).read_bytes(), name


def test_aerial_masters_outline_only_reviewed_facility_labels(monkeypatch):
    pytest.importorskip('fontTools')
    illustrations = B.DATA / 'illustrations'
    monkeypatch.syspath_prepend(str(illustrations))
    import make_aerial as aerial

    labels = []
    outline = aerial._text

    def capture(x, y, label, *args, **kwargs):
        labels.append(label)
        path = outline(x, y, label, *args, **kwargs)
        assert path.startswith('<path d="')
        return path

    monkeypatch.setattr(aerial, '_text', capture)
    assert aerial.SCENES.keys() == {scene for scene, _ in REVIEWED_AERIALS}
    preserved = {
        'aerial-spa-haesurang': '7F open-air bath',
        'aerial-heosimcheong': 'Jjimjil (3F)',
        'aerial-sisu-house': '~10°C',
    }
    for scene, (draw, title, description) in aerial.SCENES.items():
        labels.clear()
        aerial.rnd.seed(7)
        aerial._cid[0] = 0
        rendered = aerial.svgdoc(draw(), title, description).encode('utf-8')
        assert labels, scene
        for label in labels:
            assert not B.PRICE_AMOUNT.search(label), (scene, label)
            assert not B.OPERATING_TIME.search(label), (scene, label)
            assert not B.DURATION.search(label), (scene, label)
            assert not re.search(r'\b(?:free|complimentary|discounts?|rates?|fees?|day pass|last entry|walk-in)\b', label, re.I), (scene, label)
        if scene in preserved:
            assert preserved[scene] in labels
        svg = ET.fromstring(rendered)
        assert svg.get('viewBox') == '0 0 1080 1350'
        assert svg.find('.//svg:text', SVG_NS) is None
        for directory in (illustrations / 'svg', B.ROOT / 'static/img/aerial'):
            assert rendered == (directory / f'{scene}.svg').read_bytes(), (scene, directory)


def test_separate_closure_notices_use_their_own_evidence(load_price_case, monkeypatch):
    until = dt.date(2026, 11, 12)
    sauna = 'Sauna & spa closed Thu Nov 12 for maintenance'
    pool = 'Pool closed Nov 19 for maintenance (official page, checked 2026-11-01)'
    v = load_price_case('park-hyatt-seoul', [('Closed', sauna), ('Temporary closures', pool)], until)
    record_url = 'https://example.org/sauna-notice'
    monkeypatch.setitem(B.CLOSED_ALL, v['slug'], PARK_NOVEMBER | {'url': record_url})
    for today in (until, until + dt.timedelta(days=1)):
        site = B.Site(today, True)
        B.build(site, [v], [], today)
        page = site.pages[f'/finder/{v["slug"]}/']
        sauna_row = detail_cell(page, 'Closed')
        pool_row = detail_cell(page, 'Temporary closures')
        if today == until:
            assert B.E(sauna) in sauna_row and record_url in sauna_row
        else:
            assert sauna_row == f'<td>{B.UNKNOWN}</td>'
        assert B.E(pool) in pool_row and f'href="{B.E(v["source"])}"' in pool_row
        assert record_url not in pool_row and 'Official source · ' in pool_row


@pytest.mark.parametrize('source_kind', ['official_page', 'venue_reply'])
def test_explicit_closure_field_precedes_record_and_inline_citations(load_price_case, source_kind, monkeypatch):
    monkeypatch.setitem(B.CLOSED_ALL, 'park-hyatt-seoul', PARK_NOVEMBER)
    today = dt.date(2026, 11, 13)
    value = ('Closed Nov 12 (official page, checked 2026-10-18) · '
             'Pool closed Nov 19 (official page, checked 2026-10-18)')
    url = 'https://example.org/field-notice'
    v = load_price_case('park-hyatt-seoul', [('Closed', value)], today, field_evidence={
        'Closed': dict(value=value, source_kind=source_kind, source_url=url, checked_on=today.isoformat()),
    })
    row = B.fact_value_html(('Closed', value), v, today)
    if source_kind == 'official_page':
        assert B.E(value) in row and f'href="{url}"' in row
        assert 'Checked 2026.11.13' in row and 'Checked 2026-10-18' not in row
    else:
        assert row == B.UNKNOWN


@pytest.mark.parametrize('age', [90, 91])
def test_headline_date_and_evidence_are_independent_of_an_equal_reply_rate(load_price_case, age):
    today = dt.date(2026, 11, 3)
    checked = today - dt.timedelta(days=age)
    v = load_price_case('grand-josun-busan', [
        ('Price', f'Adult {{price}} (tax incl.) — official page, checked {checked}'),
        ('Guest discount rate', f'₩55,000 — venue reply, {today}'),
    ], today)
    numeric = numeric_price_part(v, today)
    assert v['price_checked'] == checked
    assert '₩55,000' in numeric and 'Official source' in numeric
    assert f'Checked {checked}' in numeric and B.dot(v['last_verified']) not in numeric
    assert (B.OUTDATED in numeric) == (age > 90)
    html = B.price_html(v, today)
    assert 'Guest discount rate:</strong> Not confirmed yet' in html
    assert 'Venue reply' not in html
    card = B.venue_card(v, today)
    assert 'data-price="1"' in card
    evidence = card.split('class="price-evidence">')[1].split('</p>')[0]
    assert f'Checked {checked}' in evidence and (B.OUTDATED in evidence) == (age > 90)


@pytest.mark.parametrize('terms,csv_fields', [
    ([('Price', 'Adult ₩55,000')], {}),
    ([('Price', 'Adult {price}'), ('Day pass', '{price}')], {}),
    ([('Booking', 'Adult {price}')], {}),
    ([('Price', 'Adult {price} — venue reply, 2026-10-18'), ('Day pass', '₩55,000')], {}),
    ([('Price', 'Adult {price} (official page and hotel reply 2026-10-18)')], {}),
    ([('Price', 'Adult {price} — third-party roundup')], {}),
    ([('Price', 'Adult {price}')], {'source_url': 'https://blog.example.org/rates'}),
    ([('Price', 'Adult {price} — official page, checked')], {}),
    ([('Price', 'Adult {price} — official page, checked 10/18')], {}),
    ([('Price', 'Adult {price} — official page, checked 2026-10-18 or 2026-10-19')], {}),
    ([('Price', 'Adult {price} — official page, checked 2026-11-04')], {}),
    ([('Price', 'Adult {price}')], {'last_verified': '2026-11-04'}),
    ([('Price', 'Adult {price}')], {'last_verified': ''}),
])
def test_unqualified_headline_is_pending_after_load(load_price_case, terms, csv_fields):
    today = dt.date(2026, 11, 3)
    v = load_price_case('grand-josun-busan', terms, today, **csv_fields)
    card = B.venue_card(v, today)
    assert v['price'] is v['price_term'] is v['price_checked'] is None
    assert 'data-price="0"' in card and 'price-short' not in card
    assert numeric_price_part(v, today) == ''


def test_partial_box_stays_pending_with_an_official_sounding_term(load_price_case):
    today = dt.date(2026, 11, 3)
    v = load_price_case('crossfit-grove-gunja', [
        ('Drop-in, single', '{price} — official source: venue site, checked 2026-10-18'),
    ], today)
    assert v['price'] is None
    assert 'data-price="0"' in B.venue_card(v, today)
    assert numeric_price_part(v, today) == ''


def test_price_can_use_the_venue_check_date(venues):
    today = dt.date(2026, 11, 3)
    v = venues['grand-josun-busan']
    numeric = numeric_price_part(v, today)
    assert v['price_checked'] == v['last_verified']
    assert '₩55,000' in numeric and 'Official source' in numeric
    assert f'Checked {B.dot(v["last_verified"])}' in numeric
    assert 'data-price="1"' in B.venue_card(v, today)


@pytest.mark.parametrize('age', [0, 90, 91, -1])
def test_field_evidence_is_scoped_across_detail_and_checklist(load_price_case, monkeypatch, age):
    today = dt.date(2026, 11, 3)
    checked = today - dt.timedelta(days=age)
    price_url = 'https://example.org/admission'
    hours_url = 'https://example.org/hours'
    terms = [('Price', 'Adult {price}'), ('Guest discount rate', 'Guest ₩55,000'),
             ('Hours', '07:00–21:00'), ('Booking', 'Call ahead after 20:30 (venue reply 2026-10-18)')]
    fields = {
        'Price': dict(value='Adult ₩55,000', source_kind='official_page', source_url=price_url, checked_on=checked.isoformat()),
        'Guest discount rate': dict(value='Guest ₩55,000', source_kind='venue_reply', source_url=price_url, checked_on='2026-10-18'),
        'Hours': dict(value='07:00–21:00', source_kind='official_page', source_url=hours_url, checked_on=checked.isoformat()),
        'last_entry': None,
    }
    v = load_price_case('grand-josun-busan', terms, today, field_evidence=fields)
    monkeypatch.setitem(B.FOREIGNER, v['slug'], dict(public_access='Yes.', last_entry='20:30'))
    site = B.Site(today, True)
    B.build(site, [v], [], today)
    page = site.pages[f'/finder/{v["slug"]}/']
    assert 'Guest ₩55,000' not in page and '20:30' not in page
    assert '<th>Last entry cutoff</th><td class="unk">Not confirmed</td>' in page
    assert ('data-price="1"' in site.pages['/finder/']) == (age >= 0)
    for key, url in (('Price', price_url), ('Hours', hours_url)):
        cell = page.split(f'<th>{key}</th><td>', 1)[1].split('</td>', 1)[0]
        if age < 0:
            assert cell == B.UNKNOWN
        else:
            assert url in cell and B.dot(checked) in cell
            assert (B.OUTDATED in cell) == (age == 91)
    assert (price_url in numeric_price_part(v, today)) == (age >= 0)


def test_changed_csv_price_invalidates_exact_field_evidence(load_price_case):
    today = dt.date(2026, 11, 3)
    v = load_price_case('grand-josun-busan', [('Price', 'Adult {price}')], today,
                        price_krw='56000', field_evidence={'Price': dict(
                            value='Adult ₩55,000', source_kind='official_page',
                            source_url='https://example.org/rates', checked_on=today.isoformat())})
    assert 'data-price="0"' in B.venue_card(v, today)
    assert '₩56,000' not in B.price_html(v, today)
    assert B.fact_value_html(v['facts'][0], v, today) == B.UNKNOWN


@pytest.mark.parametrize('reply_marker', ['venue reply', 'hotel reply', '업장 회신', '회신'])
def test_reply_confidence_blocks_only_price_and_schedule_fallback(venues, reply_marker):
    today = dt.date(2026, 11, 3)
    v = deepcopy(venues['orakai-cheonggyesan'])
    v['confidence'] = f'high (official page + {reply_marker} 2026-10-18)'
    assert B.fact_value_html(('Hours', '07:00–21:00'), v, today) == B.UNKNOWN
    assert B.fact_value_html(('Price', 'Adult ₩24,000'), v, today) == B.UNKNOWN
    assert 'Official source' in B.fact_value_html(('Facilities', 'Dry sauna'), v, today)
    assert B.amenity_labels(v)
    assert 'Official source' in B.fact_value_html(
        ('Hours', f'07:00–21:00 — official page, checked {today}'), v, today)


def test_only_independently_cited_clauses_survive(venues):
    today = dt.date(2026, 11, 3)
    v = venues['orakai-cheonggyesan']
    official = f'Adult ₩24,000 (official page, checked {today}).'
    reply = 'Discount ₩12,000 (hotel reply 2026-10-18)'
    for separator in (' · ', ' '):
        rendered = B.fact_value_html(('Price', official + separator + reply), v, today)
        assert official in rendered and 'Official source' in rendered
        assert B.UNKNOWN in rendered and '₩12,000' not in rendered
    for ambiguous in ('Adult ₩24,000 · ' + reply, official + ' Discount ₩12,000'):
        assert B.fact_value_html(('Price', ambiguous), v, today) == B.UNKNOWN
    booking = f'Book on the venue website (official page, checked {today}).'
    rendered = B.fact_value_html(('Booking', booking + ' Last entry 20:30 (venue reply 2026-10-18).'), v, today)
    assert booking in rendered and B.UNKNOWN in rendered and '20:30' not in rendered


SUNDAY_TODAY = dt.date(2026, 11, 19)
VENUE_URL = 'https://example.org/venue'
SUNDAY_URL = 'https://example.org/sunday'
SHIM_URL = 'https://example.org/closures'
WEEKDAY_HOURS = 'Mon–Fri 06:30–23:55 · Sat 13:00–17:30'
REPLY_HOURS = 'Classes at 09:00 · 10:00 · 11:00 · Closed the 4th Sunday of each month (venue reply 10/17)'


def sunday_evidence(status, age):
    return dict(status=status, source_kind='official_page', source_url=SUNDAY_URL,
                checked_on=(SUNDAY_TODAY - dt.timedelta(days=age)).isoformat())


def sunday_closure(**fields):
    return dict(closed='Sundays and public holidays', source='Official page',
                url=SHIM_URL, checked='2026-10-18') | fields


def sunday_fixture_cases():
    return {
        'fixture-sunday-open': dict(partial=True, evidence=sunday_evidence('yes', 91), legacy='no',
                                    facts=[('Hours', 'Weekdays 07:00–20:00')]),
        'fixture-sunday-closed': dict(sauna=True, venue_age=120, evidence=sunday_evidence('no', 90),
                                      legacy='yes', facts=[('Closed', 'Closed Sunday')]),
        'fixture-compound': dict(legacy='yes', facts=[('Hours (main box)', WEEKDAY_HOURS + ' · Closed Sunday')]),
        'fixture-branch': dict(csv_flag='no', facts=[("Citizens' Forest branch", 'Closed Sat and Sun')]),
        'fixture-reply': dict(csv_flag='yes', facts=[('Sunday', REPLY_HOURS)],
                              translations=[('일요일 운영', '일요일 운영')]),
        'fixture-shim': dict(partial=True, closure=sunday_closure(), facts=[('Closed', 'Sundays and public holidays')]),
        'fixture-temporary': dict(closure=sunday_closure(until='2026-11-20')),
        'fixture-reply-closure': dict(closure=sunday_closure(source='Venue reply')),
        'fixture-conflict': dict(evidence=sunday_evidence('no', 2), facts=[('Sunday', 'Open Sunday')]),
        'fixture-korean': dict(facts=[('Closed', 'Weekly closure')],
                               translations=[('휴무', '일요일 및 공휴일')]),
    }


def sunday_fixture_pages(tmp_path, monkeypatch, cases):
    """Load synthetic operations records through the same path as the release build."""
    content = tmp_path / 'content'
    content.mkdir()
    ko, en, closures = {}, {}, {}
    csv_rows = {'boxes.csv': [], 'saunas.csv': [], 'events.csv': []}
    for slug, case in cases.items():
        sauna = case.get('sauna', False)
        kind, csv_key = ('호텔 사우나', 'saunas') if sauna else ('크로스핏 박스', 'boxes')
        status = 'partial' if case.get('partial') else 'verified'
        facts = case.get('facts', [])
        ko[slug] = dict(slug=slug, csv=csv_key, kind=kind, title=slug, location='Seoul',
                        status=status, facts=case.get('translations', facts))
        en[slug] = dict(title=slug, location='Seoul', summary='', facts=facts)
        if 'evidence' in case:
            ko[slug]['sunday_evidence'] = case['evidence']
        if 'legacy' in case:
            ko[slug]['sunday'] = case['legacy']
        if 'closure' in case:
            closures[slug] = case['closure']
        checked = SUNDAY_TODAY - dt.timedelta(days=case.get('venue_age', 3))
        csv_rows[csv_key + '.csv'].append(dict(
            name=slug, city='Seoul', confidence='high (official page read)' if sauna else status,
            last_verified=checked.isoformat(), website=VENUE_URL, source_url=VENUE_URL, price_krw='',
            price_source_url=VENUE_URL, cf_listing_url='', address='', sunday_open=case.get('csv_flag', ''),
            drop_in_price_krw='', booking_url='',
        ))
    for filename, data in (('venues.json', ko), ('venues_en.json', en),
                           ('events.json', {}), ('events_en.json', {}), ('ads.json', {})):
        (content / filename).write_text(json.dumps(data), encoding='utf-8')
    with monkeypatch.context() as patch:
        patch.setattr(B, 'CLOSED_ALL', closures)
        patch.setattr(B, 'CLOSED_MONTH', {})
        patch.setattr(B, 'FOREIGNER', {})
        with patch.context() as load_patch:
            load_patch.setattr(B, 'ROOT', tmp_path)
            load_patch.setattr(B, 'read_csv', csv_rows.__getitem__)
            venues, events, *_ = B.load(SUNDAY_TODAY)
        site = B.Site(SUNDAY_TODAY, True)
        B.build(site, venues, events, SUNDAY_TODAY)
    return site.pages


def sunday_markup(pages, slug, label='Sunday'):
    card = next(card for card in pages['/finder/'].split('</article>') if f'data-slug="{slug}"' in card)
    badge = card.split('<div class="chips card-sunday">', 1)[1].split('</div>', 1)[0]
    page = pages[f'/finder/{slug}/']
    glance, notes = page.split('<h2>Source notes</h2>', 1)
    start = f'<strong>{label}:</strong> <span class="sunday-status">'
    assert glance.count(start) == 1
    assert notes.count(f'<th>{label}</th><td><span class="sunday-status">') == 1
    glance_row = glance.split(start, 1)[1].split('</div>', 1)[0]
    notes_row = notes.split(f'<th>{label}</th><td>', 1)[1].split('</td>', 1)[0]
    return card, badge, (glance_row, notes_row)


@pytest.mark.parametrize('status,age', [('yes', 90), ('yes', 91), ('no', 90), ('no', 91)])
def test_sunday_evidence_has_its_own_freshness(tmp_path, monkeypatch, status, age):
    slug = 'fixture-age'
    venue_age = 3 if age == 91 else 120
    cases = {slug: dict(partial=status == 'yes', sauna=status == 'no', venue_age=venue_age,
                        evidence=sunday_evidence(status, age))}
    pages = sunday_fixture_pages(tmp_path, monkeypatch, cases)
    checked = SUNDAY_TODAY - dt.timedelta(days=age)
    venue_checked = SUNDAY_TODAY - dt.timedelta(days=venue_age)
    card, badge, rows = sunday_markup(pages, slug)
    assert f'data-sunday="{status}"' in card
    assert B.SUN_TXT[status] in badge and (B.OUTDATED in badge) == (age == 91)
    assert f'Checked {B.dot(venue_checked)}' in card and B.dot(checked) not in card
    assert SUNDAY_URL not in card and '<dt>' not in card and '<table' not in card
    for row in rows:
        assert B.SUN_TXT[status] in row
        assert f'href="{SUNDAY_URL}"' in row and f'Checked {B.dot(checked)}' in row
        assert VENUE_URL not in row and B.dot(venue_checked) not in row
        assert (B.OUTDATED in row) == (age == 91)


@pytest.mark.parametrize('fields', [
    None, False, [], 'verified', {},
    {'status': 'unk'}, {'status': ['yes', 'no']},
    {'source_kind': 'third_party'}, {'source_kind': 'venue_reply'},
    {'source_url': ''}, {'source_url': '//example.org/sunday'}, {'source_url': 'ftp://example.org/sunday'},
    {'source_url': 'https:///sunday'}, {'source_url': 'https://example.org:invalid/sunday'},
    {'source_url': 'https://user:pass' + chr(64) + 'example.org/sunday'},
    {'checked_on': None}, {'checked_on': '11/18'}, {'checked_on': '2026.11.18'},
    {'checked_on': '2026-02-30'}, {'checked_on': '2026-11-18 or 2026-11-19'}, {'checked_on': '2026-11-20'},
])
def test_invalid_explicit_sunday_evidence_cannot_fall_back_to_shim(tmp_path, monkeypatch, fields):
    slug = 'fixture-invalid'
    if isinstance(fields, dict) and fields:
        fields = sunday_evidence('yes', 2) | fields
    pages = sunday_fixture_pages(tmp_path, monkeypatch, {
        slug: dict(evidence=fields, closure=sunday_closure(), legacy='yes', csv_flag='no'),
    })
    card, badge, rows = sunday_markup(pages, slug)
    assert 'data-sunday="unk"' in card
    assert B.SUN_TXT['unk'] in badge and B.OUTDATED not in badge
    for row in rows:
        assert B.PENDING in row and 'href=' not in row and 'Checked' not in row
    assert SHIM_URL not in pages[f'/finder/{slug}/']


def test_explicit_sunday_evidence_supersedes_valid_shim(tmp_path, monkeypatch):
    slug = 'fixture-supersedes'
    pages = sunday_fixture_pages(tmp_path, monkeypatch, {
        slug: dict(evidence=sunday_evidence('yes', 0), closure=sunday_closure()),
    })
    card, _, rows = sunday_markup(pages, slug)
    assert 'data-sunday="yes"' in card
    for row in rows:
        assert SUNDAY_URL in row and B.dot(SUNDAY_TODAY) in row and SHIM_URL not in row
    assert SHIM_URL not in pages[f'/finder/{slug}/']


@pytest.mark.parametrize('fields', [
    {'checked': ''}, {'checked': '10/18'}, {'checked': '2026-11-20'}, {'url': '/closures'},
    {'source': 'Official Instagram'}, {'closed': 'Closed Sunday this week'},
])
def test_closure_shim_requires_the_exact_dated_official_record(tmp_path, monkeypatch, fields):
    slug = 'fixture-shim-pending'
    pages = sunday_fixture_pages(tmp_path, monkeypatch, {slug: dict(closure=sunday_closure(**fields))})
    card, badge, rows = sunday_markup(pages, slug)
    assert 'data-sunday="unk"' in card and B.SUN_TXT['unk'] in badge
    for row in rows:
        assert B.PENDING in row and 'href=' not in row and 'Checked' not in row


def test_sunday_legacy_copy_and_closure_provenance(tmp_path, monkeypatch):
    pages = sunday_fixture_pages(tmp_path, monkeypatch, sunday_fixture_cases())
    for slug, label, claim in (
            ('fixture-compound', 'Sunday', 'Closed Sunday'),
            ('fixture-branch', 'Sunday', 'Closed Sat and Sun'),
            ('fixture-korean', 'Sunday', 'Weekly closure'),
            ('fixture-conflict', 'Sunday status', 'Sunday sources disagree'),
            ('fixture-temporary', 'Sunday', ''),
            ('fixture-reply-closure', 'Sunday', '')):
        card, badge, rows = sunday_markup(pages, slug, label)
        assert 'data-sunday="unk"' in card and B.SUN_TXT['unk'] in badge
        for row in rows:
            assert B.PENDING in row
            if claim:
                assert (claim in row) == (slug == 'fixture-conflict')
            assert 'href=' not in row and 'Checked' not in row
    compound = pages['/finder/fixture-compound/']
    assert compound.count(WEEKDAY_HOURS + '<small class="fact-source">Checked 2026.11.16') == 2
    assert WEEKDAY_HOURS + ' · Closed Sunday' not in compound
    _, _, branch_rows = sunday_markup(pages, 'fixture-branch')
    branch_label = B.E("Citizens' Forest branch")
    for row in branch_rows:
        assert f'<strong>{branch_label}:</strong> {B.UNKNOWN}' in row
    for slug, label in (('fixture-reply', 'Sunday status'), ('fixture-conflict', 'Sunday status')):
        page = pages[f'/finder/{slug}/']
        assert page.count('<strong>Sunday:</strong>') == page.count('<th>Sunday</th>') == 1
        _, _, rows = sunday_markup(pages, slug, label)
        assert all(B.PENDING in row for row in rows)
    reply = pages['/finder/fixture-reply/']
    assert '09:00' not in reply and '10/17' not in reply and 'Open Sunday (verified)' not in reply
    conflict = pages['/finder/fixture-conflict/']
    assert 'Open Sunday' not in conflict and 'Closed Sunday' not in conflict
    assert conflict.count('Sunday sources disagree') == 2
    assert SUNDAY_URL not in conflict
    card, _, rows = sunday_markup(pages, 'fixture-shim')
    assert 'data-sunday="no"' in card and SHIM_URL not in card
    for row in rows:
        citation = f'Checked 2026.10.18 · <a href="{SHIM_URL}"'
        assert B.SUN_TXT['no'] in row and row.count(citation) == 2
        assert '2026.11.16' not in row and VENUE_URL not in row


def test_opposing_compound_sunday_claims_keep_status_pending(tmp_path, monkeypatch):
    slug = 'fixture-contradictory'
    claim = 'Open Sunday · Closed Sunday'
    pages = sunday_fixture_pages(tmp_path, monkeypatch, {
        slug: dict(evidence=sunday_evidence('no', 2), facts=[('Hours', claim)]),
    })
    card, _, rows = sunday_markup(pages, slug)
    assert 'data-sunday="unk"' in card
    assert all(claim not in row and 'href=' not in row and 'Checked' not in row for row in rows)


@pytest.mark.parametrize('age', [90, 91, 0, -1])
def test_reply_price_terms_stay_pending_at_any_age(venues, age):
    v = deepcopy(venues['sisu-house'])
    today = dt.date(2026, 11, 3)
    checked = today - dt.timedelta(days=age)
    v['last_verified'] = today - dt.timedelta(days=200)  # venue age must not leak in
    v['facts'] = [(key, (f'Spa Basic ₩79,000 — venue reply, {checked.isoformat()}' if key == 'Price' else val))
                  for key, val in v['facts']]
    html = B.price_html(v, today)
    assert B.UNKNOWN in html and '₩79,000' not in html
    assert checked.isoformat() not in html and B.OUTDATED not in html


@pytest.mark.parametrize('override', [
    {}, {'checked_on': 'invalid'}, {'checked_on': '2026-11-04'},
    {'source_kind': 'venue_reply'}, {'source_kind': 'third_party', 'source_url': 'https://blog.example.org/rates'},
    {'source_url': 'invalid'}, {'value': 'Adult ₩56,000'},
])
def test_compact_price_field_source_and_detail_parity(load_price_case, override):
    today = dt.date(2026, 11, 3)
    field = dict(value='Adult ₩55,000', source_kind='official_page',
                 source_url='https://example.org/rates?a=1&b=2', checked_on='2026-10-24') | override
    v = load_price_case('grand-josun-busan', [('Price', 'Adult {price}')], today,
                        last_verified='2026-10-24', field_evidence={'Price': field})
    card = B.venue_card(v, today)
    numeric = numeric_price_part(v, today)
    venue = card.split('class="card-evidence">')[1].split('</p>')[0]
    assert f'href="{B.E(v["source"])}"' in venue
    assert f'data-price="{int(not override)}"' in card
    for markup in (card, B.mini_card(v, today), B.place_sheet([v], today), B.fact_strip(v, today)):
        link = f'href="{B.E(field["source_url"])}"'
        if override:
            assert not numeric and link not in markup
            assert 'price-short' not in markup and 'price-evidence' not in markup
        else:
            evidence = markup.split('class="price-evidence">')[1].split('</p>')[0]
            assert link in evidence and link in numeric and link not in venue
            assert 'Checked 2026.10.24' in evidence
