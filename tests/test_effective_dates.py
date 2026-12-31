"""1229a-06: season-ended prices/hours leave current surfaces (offline).

Synthetic spa fixture mirrors the Termeden shape: a 9/1–10/31 price, a separate
11/1–11/30 price, and a ~11/30 hours table, all written as date ranges in the
fact labels. ``checked_on`` stays separate from the effective window.
"""
from copy import deepcopy
import datetime as dt
from pathlib import Path
import re
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'site'))
import build_site as B

CHECKED = dt.date(2026, 10, 23)
SRC = 'https://example.org/spa'


@pytest.fixture
def spa():
    template = next(v for v in B.load(dt.date(2026, 12, 1))[0] if v['slug'] == 'orakai-cheonggyesan')
    v = deepcopy(template)
    v.update(
        slug='spa-fixture', title='Fixture Spa', title_ko='픽스처 스파', sub='spa',
        source=SRC, last_verified=CHECKED, stale=False,
        price='₩49,000', price_key='Price (2026.09.01–10.31)',
        price_term='Pool & Spa day pass, adult ₩49,000 (middle school and up) — official guide, checked 2026-10-23',
        price_checked=CHECKED, price_label='Day pass (adult)', price_caveat='',
        facts=[
            ['Price (2026.09.01–10.31)', 'Pool & Spa day pass, adult ₩49,000 · child ₩40,000 — official guide, checked 2026-10-23'],
            ['Price (2026.11.01–11.30)', 'Day pass adult ₩52,000 · child ₩40,000 — official guide, checked 2026-10-23'],
            ['Hours (2026.09.01–11.30)', 'Daily 09:00–17:00 — official guide, checked 2026-10-23'],
            ['Closed', 'Every Tue and Wed is a Clean Day (9/1–10/28) — official guide, checked 2026-10-23'],
        ],
        facts_ko=[
            ['요금(2026.09.01~10.31)', '종일권 대인 ₩49,000 · 소인 ₩40,000 — 공식 이용안내, 2026-10-23 확인'],
            ['요금(2026.11.01~11.30)', '종일권 대인 ₩52,000 · 소인 ₩40,000 — 공식 이용안내, 2026-10-23 확인'],
            ['운영시간(2026.09.01~11.30)', '매일 09:00–17:00 — 공식 이용안내, 2026-10-23 확인'],
            ['휴무·휴장', '매주 화·수 클린데이(9/1~10/28) — 공식 이용안내, 2026-10-23 확인'],
        ],
        c=dict(template['c'], price_hours_evidence={}),
    )
    return v


def render(v, today, lang='en'):
    B.LC.set_lang(lang)
    venues = B.localize_venues([deepcopy(v)]) if lang == 'ko' else [deepcopy(v)]
    site = B.Site(today, True, lang=lang)
    B.build(site, venues, [], today)
    return site.pages


def detail(pages, lang='en'):
    prefix = '/ko' if lang == 'ko' else ''
    return pages[prefix + '/finder/spa-fixture/']


def finder_card(pages, lang='en'):
    prefix = '/ko' if lang == 'ko' else ''
    return next(m for m in re.findall(r'<article\b.*?</article>', pages[prefix + '/finder/'], re.S)
                if 'spa-fixture' in m)


LABELS = {
    'en': ['Price (2026.09.01–10.31)', 'Price (2026.11.01–11.30)', 'Hours (2026.09.01–11.30)'],
    'ko': ['요금(2026.09.01~10.31)', '요금(2026.11.01~11.30)', '운영시간(2026.09.01~11.30)'],
}


# ------------------------------------------------------------------ unit: windows

@pytest.mark.parametrize(('key', 'expected'), [
    ('Price (2026.09.01–10.31)', (dt.date(2026, 9, 1), dt.date(2026, 10, 31), None)),
    ('Price (2026.09.01~10.31)', (dt.date(2026, 9, 1), dt.date(2026, 10, 31), None)),
    ('Price (2026-09-01-10-31)', (dt.date(2026, 9, 1), dt.date(2026, 10, 31), None)),
    ('Hours (2026.09.01–11.30)', (dt.date(2026, 9, 1), dt.date(2026, 11, 30), None)),
    ('Price (2026.12.31~2027.01.31)', (dt.date(2026, 12, 31), dt.date(2027, 1, 31), None)),
])
def test_full_year_key_range(key, expected):
    p = B.effective_period(key, 'x')
    assert (p.valid_from, p.valid_through, p.review) == expected
    assert p.source == 'key' and p.fail_closed is False


def test_backward_cross_year_range_stays_reviewed_not_expired():
    p = B.effective_period('Price (2026.12.31~01.31)', 'x')
    assert p.review == 'invalid-dates' and p.fail_closed is False
    assert p.valid_from is None and p.valid_through is None
    assert B.period_is_current(p, dt.date(2027, 1, 15))


@pytest.mark.parametrize(('key', 'review'), [
    ('Price (9/1–10/31)', 'yearless'),
    ('Price (2026.09.01~10.31, 2026.11.01~11.30)', 'multiple'),
    ('Price (2026.09~10)', 'partial'),
    ('Price (Sep–Oct)', 'partial'),
])
def test_ambiguous_key_ranges_stay_current_under_review(key, review):
    p = B.effective_period(key, 'x')
    assert p.review == review and p.fail_closed is False
    assert B.period_is_current(p, dt.date(2027, 1, 1))


def test_value_body_range_is_review_only():
    p = B.effective_period('Price', 'Adult ₩49,000 (9/1–10/31) — official guide')
    assert p.review == 'value-range' and B.period_is_current(p, dt.date(2026, 12, 1))


def test_no_range_is_open_ended():
    p = B.effective_period('Price', 'Adult ₩49,000 — official guide, checked 2026-10-23')
    assert p.review is None and p.source == 'none' and p.fail_closed is False
    assert B.period_is_current(p, dt.date(2099, 1, 1))


@pytest.mark.parametrize(('structured', 'expect'), [
    ({'valid_from': '2026-09-01', 'valid_through': '2026-10-31'}, (dt.date(2026, 9, 1), dt.date(2026, 10, 31), None, False)),
    ({'valid_from': '2026-09-01'}, (dt.date(2026, 9, 1), None, None, False)),
    ({'valid_through': '2026-10-31'}, (None, dt.date(2026, 10, 31), None, False)),
    ({'valid_through': '2026-13-45'}, (None, None, 'invalid-dates', True)),
    ({'valid_from': '2026-11-30', 'valid_through': '2026-11-01'}, (None, None, 'invalid-dates', True)),
])
def test_structured_windows(structured, expect):
    p = B.effective_period('Price', 'x', structured=structured)
    assert (p.valid_from, p.valid_through, p.review, p.fail_closed) == expect
    assert p.source == 'structured'


def test_structured_window_is_independent_of_checked_on():
    p = B.effective_period('Price', 'x', structured={'valid_through': '2026-11-30'})
    # Recently re-checked but window ended -> not current.
    assert not B.period_is_current(p, dt.date(2026, 12, 1))
    assert B.period_is_current(p, dt.date(2026, 11, 30))


# ------------------------------------------------------------------ row gating

def test_row_is_expired_gates_closure_out(spa):
    closed = ('Closed', 'Every Tue and Wed is a Clean Day (9/1–10/28)')
    assert B.row_is_expired(*closed, dt.date(2026, 12, 1)) is False


@pytest.mark.parametrize(('key', 'today', 'expired'), [
    ('Price (2026.09.01–10.31)', dt.date(2026, 10, 31), False),
    ('Price (2026.09.01–10.31)', dt.date(2026, 11, 1), True),
    ('Price (2026.11.01–11.30)', dt.date(2026, 11, 30), False),
    ('Price (2026.11.01–11.30)', dt.date(2026, 12, 1), True),
    ('Hours (2026.09.01–11.30)', dt.date(2026, 11, 30), False),
    ('Hours (2026.09.01–11.30)', dt.date(2026, 12, 1), True),
])
def test_row_is_expired_boundaries(key, today, expired):
    assert B.row_is_expired(key, 'x', today) is expired


def test_active_rows_keeps_sunday_and_visitor_and_closure(spa):
    rows = [
        B.SundayStatus('Sunday', 'Open Sunday (verified)'),
        B.VisitorFact('Drop-in for visitors', 'Yes.'),
        ('Closed', 'Every Tue and Wed is a Clean Day (9/1–10/28)'),
        ('Hours (2026.09.01–11.30)', 'Daily 09:00–17:00'),
    ]
    active, expired = B.active_rows(rows, spa, dt.date(2026, 12, 1))
    assert [r[0] for r in active] == ['Sunday', 'Drop-in for visitors', 'Closed']
    assert [r[0] for r in expired] == ['Hours (2026.09.01–11.30)']


# ------------------------------------------------------------------ surfaces

@pytest.mark.parametrize('lang', ['en', 'ko'])
def test_price_and_hours_hide_after_season_end(spa, lang):
    pages = render(spa, dt.date(2026, 12, 1), lang)
    page = detail(pages, lang)
    card = finder_card(pages, lang)
    assert 'data-price="0"' in card
    assert '₩49,000' not in card and '₩52,000' not in card
    # No current price/hours rows on the detail surface.
    for token in LABELS[lang]:
        assert token not in page.split('past-facts', 1)[0]
    assert 'past-facts' in page and 'Period ended' in page
    if lang == 'en':
        assert 'Price: Not confirmed yet' in page
        assert 'Hours pending official confirmation' in page
    else:
        assert '가격: 확인 중' in page
        assert '운영시간은 공식 확인 중' in page


@pytest.mark.parametrize('lang', ['en', 'ko'])
def test_headline_price_survives_within_window(spa, lang):
    pages = render(spa, dt.date(2026, 10, 31), lang)
    page = detail(pages, lang)
    card = finder_card(pages, lang)
    assert 'data-price="1"' in card
    assert '₩49,000' in card
    assert LABELS[lang][0] in page
    assert LABELS[lang][1] not in page.split('past-facts', 1)[0]  # future row hidden


def test_first_price_is_not_reused_after_expiry(spa):
    # On 11/1 the 9/1–10/31 headline is gone and the 11/1–11/30 row is *not* auto-promoted.
    pages = render(spa, dt.date(2026, 11, 1), 'en')
    card = finder_card(pages, 'en')
    assert 'data-price="0"' in card
    page = detail(pages, 'en')
    current = page.split('past-facts', 1)[0]
    assert 'Price (2026.09.01–10.31)' not in current
    assert 'Price (2026.11.01–11.30)' in current  # current price row still listed


def test_past_block_republishes_no_amount(spa):
    pages = render(spa, dt.date(2026, 12, 1), 'en')
    block = detail(pages, 'en').split('past-facts', 1)[1].split('</details>', 1)[0]
    assert '₩' not in block
    assert block.count('Period ended') == 3


def test_past_block_republishes_no_amount(spa):
    pages = render(spa, dt.date(2026, 12, 1), 'en')
    block = detail(pages, 'en').split('past-facts', 1)[1].split('</details>', 1)[0]
    assert '₩' not in block
    assert block.count('Period ended') == 3


def test_outdated_badge_is_independent_of_window(spa):
    # Window still current but check date is 91 days old -> badge shows.
    v = deepcopy(spa)
    v['last_verified'] = dt.date(2026, 10, 31) - dt.timedelta(days=91)
    pages = render(v, dt.date(2026, 10, 31), 'en')
    assert B.OUTDATED in detail(pages, 'en')
    # Window ended but check is recent -> no badge, still hidden.
    v2 = deepcopy(spa)
    v2['last_verified'] = dt.date(2026, 12, 1)
    pages2 = render(v2, dt.date(2026, 12, 1), 'en')
    assert B.OUTDATED not in detail(pages2, 'en')
    assert 'data-price="0"' in finder_card(pages2, 'en')


# ------------------------------------------------------------------ schedule output

def test_effective_change_schedule_lists_boundaries(spa):
    sched = B.effective_change_schedule([spa], dt.date(2026, 12, 1))
    got = {(e['change_date'], e['key'], e['reason']) for e in sched if e['kind'] == 'schedule'}
    assert (dt.date(2026, 11, 1).isoformat(), 'Price (2026.09.01–10.31)', 'expires') in got
    assert (dt.date(2026, 12, 1).isoformat(), 'Price (2026.11.01–11.30)', 'expires') in got
    assert (dt.date(2026, 12, 1).isoformat(), 'Hours (2026.09.01–11.30)', 'expires') in got
    assert (dt.date(2026, 9, 1).isoformat(), 'Price (2026.09.01–10.31)', 'starts') in got


def test_schedule_stdout_uses_en_labels_and_no_amounts(spa, capsys):
    # Emulate the main() print path directly (language-neutral, EN labels).
    for entry in sorted(B.effective_change_schedule([spa], dt.date(2026, 12, 1)),
                        key=lambda e: (e['change_date'] or '', e['slug'], e['key'], e['reason'])):
        if entry['kind'] == 'schedule':
            print(f'EFFECTIVE-SCHEDULE {entry["change_date"]} {entry["slug"]} {entry["reason"]} "{entry["key"]}"')
    out = capsys.readouterr().out
    assert 'EFFECTIVE-SCHEDULE 2026-12-01 spa-fixture expires "Hours (2026.09.01–11.30)"' in out
    assert '₩' not in out and '@' not in out and 'http' not in out
