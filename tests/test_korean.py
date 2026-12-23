"""Korean /ko/ routes, language switcher, and SEO pairs."""
import datetime as dt
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'site'))
import build_site as B
import i18n as LC

TODAY = dt.date(2026, 12, 20)


def bilingual():
    venues, events, *_ = B.load(TODAY)
    site = B.Site(TODAY, True)
    LC.set_lang('en')
    B.build(site, venues, events, TODAY)
    LC.set_lang('ko')
    site.lang = 'ko'
    B.build(site, B.localize_venues(venues), B.localize_events(events), TODAY)
    LC.set_lang('en')
    return site, venues


def test_korean_routes_cover_english_inventory():
    site, venues = bilingual()
    english = [path for path in site.pages if path != '/404.html' and not path.startswith('/ko')]
    for path in english:
        ko = '/ko/' if path == '/' else '/ko' + path
        assert ko in site.pages, path
    assert len([path for path in site.pages if path.startswith('/ko/finder/') and path != '/ko/finder/']) == len(venues) == 49
    assert '/ko/' in site.pages and '/ko/finder/' in site.pages
    assert '/ko/guide/' in site.pages and '/ko/archive/' in site.pages
    assert '/ko/magazine/' in site.pages and '/ko/saved/' in site.pages


def test_korean_pages_use_lang_hreflang_and_switcher():
    site, venues = bilingual()
    home = site.pages['/ko/']
    finder = site.pages['/ko/finder/']
    detail = site.pages[f'/ko/finder/{venues[0]["slug"]}/']
    english = site.pages['/']
    assert '<html lang="ko">' in home and '<html lang="en">' in english
    assert 'href="/ko/"' in english and 'href="/"' in home
    assert 'hreflang="ko"' in home and 'hreflang="en"' in home and 'hreflang="x-default"' in home
    assert 'lang-switch' in home and 'lang-switch' in finder
    assert '확인일' in detail and '방문객 이용' in detail and '공식 출처' in detail
    assert '근본템' not in home + finder + detail
    assert '한국에서 땀 흘리기' in home
    assert site.pages['/ko/join/welcome/']
    assert '/ko/join/welcome/' in site.noindex
