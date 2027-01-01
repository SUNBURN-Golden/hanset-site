"""Hardened fields.py rules (2026-10-29): unconfirmed text yields nothing, tattoo policies map
exactly as stated, cold-plunge mentions require an explicit bath, rapid-cold plunge is never
inferred. All text is synthetic."""
import pytest
from hanset_active.extract.fields import extract

def fields(text):
    return [(r['field'], r['value']) for r in extract(text)]

def bath_tokens(text):
    return next((r['value'] for r in extract(text) if r['field'] == 'bath_composition'), [])

@pytest.mark.parametrize('text', [
    'Prices/day pass/tattoo/foreigner rules Not confirmed.',
    'Prices/tattoo Not confirmed. 전화번호 게시하지 않음.',
    'Price not shown on official page',
    'Tattoo policy 미확인',
    '1일권 가격 미정',
    '타투 정책 확인 중',
    '타투',
    'Hours 확인 안 됨',
    'unconfirmed from an official page',
    'Not applicable / not public',
    'Tattoos allowed but price not listed.',
])
def test_unconfirmed_boilerplate_yields_nothing(text):
    assert extract(text) == []

def test_soft_hedge_stays_ambiguous_not_silent():
    rows = [r for r in extract('Day pass 25000 KRW maybe') if r['field'] == 'price_day_pass']
    assert rows and all(r['ambiguous'] for r in rows)  # kept for review, never a value


def test_day_pass_cue_is_explicit_and_preserves_ambiguity():
    rows = extract('1일권 20,000원')
    assert len(rows) == 1 and not rows[0]['ambiguous']
    assert rows[0]['field'] == 'price_day_pass'
    assert rows[0]['value'] == {'amount': 20000, 'ticket': 'day_pass', 'scope': 'unspecified'}
    ambiguous = extract('1일권 20,000원 또는 25,000원')
    assert len(ambiguous) == 2 and all(row['ambiguous'] for row in ambiguous)


@pytest.mark.parametrize('separator', [',', ';', '，', '；'])
def test_race_cue_does_not_block_hours_in_a_separate_clause(separator):
    text = f'HYROX classes by appointment{separator} sauna opening hours 06:00-22:00'
    assert fields(text) == [('hours', {'hours': '06:00-22:00', 'scope': 'unspecified', 'facility': 'sauna'})]


def test_hyrox_heat_is_not_opening_hours():
    assert fields('HYROX MEN 8:30 - 11:00') == []


@pytest.mark.parametrize('text,value', [
    ('Tattoos not admitted.', 'not_allowed'),
    ('문신·피부병 환자 출입금지', 'not_allowed'),
    ('타투 입장 불가', 'not_allowed'),
    ('tattoo >15cm needs patch', 'cover_required'),
    ('tattoos 15x15cm or larger permitted only when covered with a patch or personal rash guard', 'cover_required'),
    ('문신 커버/스티커 필요', 'cover_required'),
    ('visitors with tattoos may be restricted', 'conditional'),
    ('tattoos must be covered', 'cover_required'),
    ('문신 허용', 'allowed'),
    ('tattoos not prohibited', 'allowed'),
])
def test_tattoo_maps_exactly_as_stated(text, value):
    assert ('tattoo_policy', value) in fields(text)

@pytest.mark.parametrize('text', [
    'hot/cold baths',
    'cold/hot baths',
    'hot and cold baths',
    'hot/cold/very-hot baths',
    'Four hot baths, one cold',
    'two cold baths and a hot bath',
    'cold bath',
    '냉탕',
    'cold plunge',
])
def test_explicit_cold_mentions_give_cold_bath(text):
    assert '냉탕' in bath_tokens(text)

@pytest.mark.parametrize('text', [
    '14°C cold shower',          # a cold shower is not a cold plunge
    'cold showers available',
    'Six large baths',           # baths without a cold mention
    'no cold bath',
    'hot baths only',
])
def test_no_cold_plunge_without_an_explicit_cold_bath(text):
    assert '냉탕' not in bath_tokens(text)

@pytest.mark.parametrize('text', [
    '냉온탕은 없습니다', '냉탕은 없어요', '냉·온탕이 미운영', '냉탕도 없어요',
    '냉탕은 제공하지 않습니다', '냉탕은 운영하지 않습니다', '냉탕은 없습니다',
    '건/습식 사우나는 운영하지 않습니다', '습식 사우나는 제공하지 않습니다',
])
def test_negated_baths_yield_no_evidence(text):
    assert extract(text) == []


@pytest.mark.parametrize('separator', ['/', '·', ','])
def test_abbreviated_dry_and_wet_sauna_lists(separator):
    assert bath_tokens(f'건{separator}습식 사우나') == ['건식', '습식']


def test_rapid_cold_plunge_never_inferred_from_cold_baths():
    for text in ('hot/cold baths available', 'Four hot baths, one cold'):
        assert not any(r['field'] == 'rapid_cold_plunge' for r in extract(text))
    # A cold-plunge temperature within [1,15]°C yields only an ambiguous review candidate, never a fact.
    rapid = [r for r in extract('cold plunge 12°C') if r['field'] == 'rapid_cold_plunge']
    assert rapid and all(r['ambiguous'] for r in rapid)

@pytest.mark.parametrize('text,value', [
    ('급냉탕 있음', True),
    ('급냉탕 없음', False),
    ('급냉탕은 제공하지 않습니다', False),
    ('rapid cold plunge available', True),
])
def test_rapid_cold_plunge_only_when_explicitly_named(text, value):
    assert ('rapid_cold_plunge', value) in fields(text)

@pytest.mark.parametrize('text', [
    '업장 회신(예시, 이메일): 급랭탕 언급 없음; 냉탕 약 20℃',
    '급냉탕에 대한 언급이 없음',
    '급냉탕 정보 없음',
    '급랭탕(10~16℃) 기재 없음',
    'rapid cold plunge not mentioned',
])
def test_no_mention_of_rapid_plunge_is_not_absence(text):
    assert not any(r['field'] == 'rapid_cold_plunge' for r in extract(text))


def test_no_mention_keeps_other_values_in_the_sentence():
    rows = fields('업장 회신(예시, 이메일): 급랭탕 언급 없음; 냉탕 약 20℃')
    assert ('cold_bath_temp_c', 20.0) in rows
    assert ('rapid_cold_plunge', False) in fields('급랭탕(10~16℃) 없음, 냉탕 20℃')


def test_english_bath_words_map_to_canonical_tokens():
    assert set(bath_tokens('Finnish dry and wet saunas, steam and ice bath')) >= {'건식', '습식', '아이스배스'}
    assert '건식' in bath_tokens('wet+dry sauna')

@pytest.mark.parametrize('text', ['hot baths and one cold shower', 'cold room beside hot baths', 'cold air and baths'])
def test_unrelated_cold_words_are_not_baths(text):
    assert '냉탕' not in bath_tokens(text)


def test_tattoo_patch_mention_alone_is_not_permission():
    assert not any(r['field'] == 'tattoo_policy' for r in extract('Tattoo patches for sale'))
    assert ('tattoo_policy', 'not_allowed') in fields('Tattoos not admitted even with a patch')


@pytest.mark.parametrize('quote', [
    '<법적보호자> 동반없는 만 19세 미만 청소년은 22:00 ~ 05:00까지 입장을 제한',
    '청소년 입장 제한 시간 22:00~05:00',
    'Entry is restricted from 10 pm to 5 am',
])
def test_entry_restriction_window_is_not_opening_hours(quote):
    assert not [r for r in extract(quote) if r['field'] == 'hours']


@pytest.mark.parametrize('separator', [', ', '; ', '. ', '\n'])
def test_restrictions_do_not_hide_opening_hours_in_a_different_clause(separator):
    opening = '운영시간 06:00~21:00'
    restriction = '입장 제한 시간 22:00~05:00'
    for text in (opening + separator + restriction, restriction + separator + opening):
        assert [r['value']['hours'] for r in extract(text) if r['field'] == 'hours'] == ['06:00-21:00']


# --- 0101b-01 · Q1 evidence gap: rapid cold plunge / cold temp / foreigner / tattoo ---

def _rows(text, field):
    return [r for r in extract(text) if r['field'] == field]


@pytest.mark.parametrize('text,expected_cold', [
    ('급냉탕 5℃', 5.0),
    ('급냉탕 5~15℃', [5.0, 15.0]),
])
def test_rapid_cold_plunge_named_with_temperature(text, expected_cold):
    assert ('rapid_cold_plunge', True) in fields(text)
    assert ('cold_bath_temp_c', expected_cold) in fields(text)
    assert all(not r['ambiguous'] for r in _rows(text, 'rapid_cold_plunge'))


def test_rapid_cold_plunge_bare_name_and_list():
    assert ('rapid_cold_plunge', True) in fields('급냉탕, 냉탕, 온탕')
    assert ('rapid_cold_plunge', False) in fields('급냉탕, 냉탕, 온탕 없음')
    assert ('rapid_cold_plunge', True) in fields('급냉탕 있음, 온탕 없음')


def test_rapid_cold_plunge_ambiguous_or_rejected():
    planned = _rows('급냉탕 설치 예정', 'rapid_cold_plunge')
    assert planned and all(r['ambiguous'] for r in planned)  # never a fact
    assert not _rows('급냉탕 최고! 후기', 'rapid_cold_plunge')


@pytest.mark.parametrize('text,sauna,cold', [
    ('사우나 90℃ 냉탕 12℃', 90.0, 12.0),
    ('냉탕 12℃ 사우나 90℃', 90.0, 12.0),
])
def test_cold_vs_sauna_temperature_classification(text, sauna, cold):
    rows = fields(text)
    assert ('sauna_temp_c', sauna) in rows
    assert ('cold_bath_temp_c', cold) in rows


@pytest.mark.parametrize('text', ['사우나 90℃', '온탕 40℃', '냉수 샤워 14℃', 'cold shower 14°C'])
def test_hot_shower_and_sauna_temps_never_become_cold(text):
    assert not _rows(text, 'cold_bath_temp_c')


def test_sauna_temp_alone_yields_no_rapid_candidate():
    assert ('sauna_temp_c', 90.0) in fields('사우나 90℃')
    assert not _rows('사우나 90℃', 'rapid_cold_plunge')


@pytest.mark.parametrize('text,cold,rapid_ambiguous', [
    ('냉탕 12℃', 12.0, True),
    ('냉탕 20℃', 20.0, False),
    ('냉탕 10~20℃', [10.0, 20.0], False),
])
def test_cold_temperature_rapid_candidate_threshold(text, cold, rapid_ambiguous):
    assert ('cold_bath_temp_c', cold) in fields(text)
    rapid = _rows(text, 'rapid_cold_plunge')
    if rapid_ambiguous:
        assert rapid and all(r['ambiguous'] for r in rapid)
    else:
        assert not rapid


@pytest.mark.parametrize('text', ['水風呂 12℃', '冷水 10℃'])
def test_japanese_cold_bath_words_give_temperature(text):
    assert any(r['field'] == 'cold_bath_temp_c' for r in extract(text))


@pytest.mark.parametrize('text,value', [
    ('外国人 利用可能', 'accepted'),
    ('外国人 入場不可', 'not_allowed'),
    ('外国人 パスポート 提示', 'id_required'),
    ('외국인 여권 제시 필요', 'id_required'),
    ('외국인 이용 불가', 'not_allowed'),
])
def test_foreigner_japanese_and_passport_cues(text, value):
    assert ('foreigner_policy', value) in fields(text)


@pytest.mark.parametrize('text', [
    'Tourist Pass for Foreigners available',
    'Mobile Passport required',
    'Privacy policy passport copy required',
])
def test_foreigner_generic_passport_chrome_yields_nothing(text):
    assert not _rows(text, 'foreigner_policy')


@pytest.mark.parametrize('text', ['タトゥー 入場不可', '문신 입장 제한'])
def test_tattoo_japanese_and_korean_restriction(text):
    assert ('tattoo_policy', 'not_allowed') in fields(text)


def test_maintenance_window_is_not_opening_hours():
    assert not _rows('사우나 정기 점검 13:00~14:00', 'hours')
