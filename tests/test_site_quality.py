"""Offline release, input review and browser-free search checks."""
import datetime as dt
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'site'))
import build_site as B
import check_mobile
import check_quality as Q
from test_explorer import Elements, FINDER_HARNESS

TODAY = dt.date(2026, 12, 20)


def venue(slug, city, *, box=False):
    return dict(
        slug=slug, title='Fixture ' + slug, title_ko='테스트 지점', city=city, city_ko=city,
        location='District', location_ko='지역', area='Center', city_key=city.lower(),
        summary='A fixture venue.',
        kind='CrossFit Box' if box else 'Hotel Sauna', kind_key='box' if box else 'sauna',
        sub='box' if box else 'hotel', c={'kind': '크로스핏 박스' if box else '호텔 사우나', 'hyrox': box},
        facts=[('Booking', 'Book ahead.'), ('Facilities', 'Showers.')], facts_ko=[], tips=[], unverified=[],
        price=None, price_checked=None, source='https://fixture.test/venue', website='', booking='',
        off={'cf': '', 'hyrox': ''}, last_verified=TODAY - dt.timedelta(days=90), status='verified',
        sunday='unk', sunday_evidence=None, hyrox=box, order=0, address='', extra_sources=[])


@pytest.fixture
def rendered(monkeypatch):
    venues = [venue('alpha', 'Seoul'), venue('beta', 'Busan'), venue('gamma', 'Seoul', box=True)]
    article = dict(slug='story', title_en='The fixture', deck_en='A sample story.', category='Sauna',
                   date='2026-10-12', lang='en', 본문='A paragraph.', 출처='')
    article.update({'3줄 요약': '', '안내 문구': ''})
    monkeypatch.setattr(B, 'ARTICLES', [article])
    monkeypatch.setattr(B, 'parse_article', lambda row: row)
    monkeypatch.setattr(B, 'FOREIGNER', {})
    monkeypatch.setattr(B, 'CLOSED_ALL', {})
    monkeypatch.setattr(B, 'CLOSED_MONTH', {})
    for key in ('ARCHIVE', 'AERIAL'):
        monkeypatch.setattr(B, key, [])
    result = B.Site(TODAY, True)
    B.build(result, venues, [], TODAY)
    return result


def test_home_finder_same_results_and_history(rendered):
    elements = Elements(rendered.pages['/']).elements
    records = [(a['data-search'], elements[i+1][1]['href'].split('/')[2])
               for i, (tag, a) in enumerate(elements) if 'data-search' in a]
    finder = Elements(rendered.pages['/finder/']).elements
    assert sorted(records) == sorted((a['data-name'], a['data-slug']) for tag, a in finder if 'data-slug' in a)
    payload = {'elements': finder, 'records': records,
               'script': (B.ROOT / 'static/js/finder.js').read_text(),
               'home': (B.ROOT / 'static/js/search.js').read_text()}
    check = FINDER_HARNESS + r"""
    const field = new Element(), list = new Element(), finder = new Element(), count = new Element();
    field.form = new Element();
    const records = input.records.map(([text, slug]) => Object.assign(new Element({'data-search': text}), {slug}));
    list.querySelectorAll = () => records;
    const document = {getElementById: id => ({'home-q': field,'search-results': list, 'search-count': count, 'open-finder': finder}[id])};
    const location = {search: '', pathname: '/', hash: ''};
    const window = new Element();
    vm.runInNewContext(input.home, {document, location, window, URLSearchParams, history: {replaceState(){}}});
    for (const [query, expected] of [
      ['seoul sauna', 'alpha'], ['busan sauna', 'beta'], ['서울 사우나', 'alpha'],
      ['  SEOUL  crossfit  ', 'gamma'], ['hyrox', 'gamma'], ['지역   서울  크로스핏', 'gamma']
    ]) {
      field.value = query; field.fire('input');
      const home = records.filter(r => !r.hidden).map(r => r.slug);
      assert.deepEqual(home, [expected]);
      const state = boot('?' + finder.search);
      assert.deepEqual(state.visible().map(r => r.dataset.slug), home);
      state.change('sunday','yes');
      assert.equal(state.ids['f-no-sunday'].hidden, false);
      state.change('q', 'missing');
      assert.equal(state.ids['f-no-sunday'].hidden, true);
      state.location.search = '?' + finder.search; state.window.fire('popstate');
      assert.deepEqual(state.visible().map(r => r.dataset.slug), home);
    }
    """
    subprocess.run(['node', '-e', check], input=json.dumps(payload), text=True, timeout=15, check=True)


def test_detail_order_and_unknowns(rendered):
    for key in ('alpha', 'beta', 'gamma'):
        page = rendered.pages[f'/finder/{key}/']
        headings = ['Entry &amp; visitor rules', 'Price', 'Hours &amp; Closed', 'Booking', 'Facilities &amp; temperatures']
        positions = [page.index(f'<h3>{title}</h3>') for title in headings]
        assert positions == sorted(positions)
        assert page.count('<details class="pending-facts">') == 1
        outside = re.sub('<details.*?</details>', '', page, flags=re.S)
        assert outside.count('Not confirmed') <= 3
        assert 'Book ahead.' in outside and 'Showers.' in outside
        assert 'Checked 2026.09.21' in outside and 'https://fixture.test/venue' in outside


def test_release_metadata_and_mutations(rendered, tmp_path):
    pages = rendered.pages
    for route, markup in pages.items():
        path = tmp_path / route.lstrip('/')
        if route.endswith('/'):
            path /= 'index.html'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(markup)
    default = tmp_path / B.DEFAULT_IMAGE.lstrip('/')
    default.parent.mkdir(parents=True)
    default.write_bytes(b'fixture')
    (tmp_path / Q.artifact.VERIFICATION).write_text('verified')
    (tmp_path / 'robots.txt').write_text(f'User-agent: *\nAllow: /\nSitemap: {B.SITE_URL}/sitemap.xml\n')
    urls = [u for u in pages if u not in rendered.noindex and u != '/404.html']
    entries = ''.join(f'<url><loc>{B.SITE_URL}{u}</loc></url>' for u in urls)
    sitemap = tmp_path / 'sitemap.xml'
    sitemap.write_text('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + entries + '</urlset>')
    assert Q.release_report(tmp_path) == {'pages': len(urls), 'errors': {}}
    emitted = tmp_path / 'venues.json'
    emitted.write_text(json.dumps({'_readme': '광고', '@type': 'Person',
                                   'text': 'fixture' + chr(64) + 'example.invalid'}))
    assert Q.release_report(tmp_path)['errors'] == {
        'wording.advertising': 1, 'privacy.personal': 1, 'contact.email': 1}
    emitted.unlink()
    assert rendered.modified['/finder/alpha/'] == TODAY - dt.timedelta(days=90)
    assert rendered.modified['/magazine/story/'] == dt.date(2026, 10, 12)
    assert rendered.modified['/'] is None
    page = tmp_path / 'finder/alpha/index.html'
    page.write_text(page.read_text().replace('"Place"', '"Place","rating":5')
                    .replace('rel="canonical"', 'rel="alternate"')
                    .replace('property="og:type"', 'property="og:unknown"')
                    .replace('</head>', '<meta name="robots" content="noindex"></head>'))
    sitemap.write_text(sitemap.read_text().replace(f'<url><loc>{B.SITE_URL}/guide/</loc></url>', ''))
    assert Q.release_report(tmp_path)['errors'] == {
        'sitemap_coverage': 1, 'json_ld': 1, 'canonical': 1, 'open_graph': 1, 'noindex': 1}


def metadata_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key.casefold()
            yield from metadata_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from metadata_keys(child)


def test_metadata_fields(rendered):
    publisher = {'@type': 'Organization', 'name': 'HANSET', 'url': B.SITE_URL + '/'}
    schemas = {}
    for route, markup in rendered.pages.items():
        page = Q.Page(markup)
        if route in rendered.noindex or route == '/404.html':
            assert not page.fields['script']
            continue
        nodes = [json.loads(raw) for raw in page.fields['script']]
        assert nodes
        assert 'MZ 사우나' not in json.dumps([nodes, page.fields], ensure_ascii=False)
        if route == '/':
            home, = nodes
            assert home['@type'] == 'WebSite'
            assert home['publisher'].pop('email') == 'hanset@soulbound.co.kr'
            assert home['publisher'] == publisher
        forbidden = {'telephone', 'email', 'price', 'pricerange', 'hours', 'openinghours',
                     'rating', 'aggregaterating', 'address'}
        assert forbidden.isdisjoint(metadata_keys(nodes))
        schemas[route] = nodes

    story, crumbs = schemas['/magazine/story/']
    assert story['publisher'] == publisher
    assert story['dateModified'] == story['datePublished'] == '2026-10-12'
    assert crumbs['@type'] == 'BreadcrumbList'
    listing, = schemas['/finder/']
    cards = Q.Page(rendered.pages['/finder/']).cards
    assert set(cards) == {'alpha', 'beta', 'gamma'}
    assert listing['itemListElement'] == [
        {'@type': 'ListItem', 'position': i, 'url': f'{B.SITE_URL}/finder/{slug}/'}
        for i, slug in enumerate(cards, 1)]
    place, crumbs = schemas['/finder/alpha/']
    assert place == {'@context': 'https://schema.org', '@type': 'Place',
                     'name': 'Fixture alpha', 'url': B.SITE_URL + '/finder/alpha/'}
    assert [entry['item'] for entry in crumbs['itemListElement']] == [
        B.SITE_URL + path for path in ('/', '/finder/', '/finder/alpha/')]


def test_schema_rejects_nested_fields(rendered):
    for route, index, path, keys in [
        ('/', 0, ('publisher',), ['email', 'telephone']),
        ('/magazine/story/', 0, ('publisher',), ['email', 'telephone']),
        ('/finder/alpha/', 1, ('itemListElement', 2),
         ['email', 'telephone', 'price', 'openingHours', 'aggregateRating']),
    ]:
        page = Q.Page(rendered.pages[route])
        assert Q.schema_valid(page, route, [])
        original = page.fields['script'][index]
        for key in keys:
            node = target = json.loads(original)
            for part in path:
                target = target[part]
            target[key] = 'fixture'
            page.fields['script'][index] = json.dumps(node)
            assert not Q.schema_valid(page, route, [])


@pytest.mark.parametrize('exists', [True, False])
def test_social_image_and_safe_script(monkeypatch, tmp_path, exists):
    monkeypatch.setattr(B, 'ROOT', tmp_path)
    image = tmp_path / 'static/img/magazine/example.webp'
    image.parent.mkdir(parents=True)
    if exists:
        image.write_bytes(b'fixture')
    article = {'본문': 'Image: /assets/img/magazine/example.webp | An illustration',
               'date': '2026-11-01', 'modified': '2026-11-02'}
    title = '</script><b>sample</b>'
    html = B.social_metadata('/magazine/example/', title, article=article)
    assert title not in html
    page = Q.Page(html)
    story = json.loads(page.fields['script'][0])
    expected = '/assets/img/magazine/example.webp' if exists else B.DEFAULT_IMAGE
    assert story['image'] == page.one('og:image') == B.SITE_URL + expected
    assert story['dateModified'] == '2026-11-02'
    assert story['headline'] == title
    assert json.loads(page.fields['script'][1])['@type'] == 'BreadcrumbList'


def test_source_review_and_content_age():
    old = venue('old', 'Seoul')
    old.update(website='https://blog.example.org/', last_verified=TODAY - dt.timedelta(days=91))
    event = dict(slug='invalid identifier', end=TODAY - dt.timedelta(days=1))
    report = Q.content_report(TODAY, [old, venue('due', 'Seoul')], [event], closures={},
                              month={'month': '2026-11', 'items': [{}]}, feed=[], creators=[], articles=[])
    assert report['counts'] == {'due_soon': 1, 'outdated': 1, 'refresh_calendar': 1, 'ended': 1, 'review_source': 1}
    assert 'invalid identifier' not in str(report) and 'blog.example.org' not in str(report)


def test_offline_browser_asset_guard(tmp_path):
    (tmp_path / 'index.html').write_text('<h1>Fixture</h1>')
    assert check_mobile.local_asset(tmp_path, 'https://release.test/?q=abc') == tmp_path / 'index.html'
    for url in ['https://other.test/', 'https://release.test/../index.html',
                'https://release.test/%2e%2e/index.html', 'https://release.test/test.env']:
        assert check_mobile.local_asset(tmp_path, url) is None


@pytest.fixture
def inputs(tmp_path):
    content = tmp_path / 'site/content'
    content.mkdir(parents=True)
    for name in ('events', 'venues'):
        (content / f'{name}.json').write_text('{}')
    for name in Q.manifest.CSV_FIELDS:
        (tmp_path / name).write_text('name\n')
    return content


@pytest.mark.parametrize('record', [
    {'facts': [['광'], ['고']]},
    {'price_label': 'per person'},
    {'price_label': 'per person', 'other': 'neutral'},
    {'contact': "hanset@soulbound.co.kr"},
])
def test_json_input_boundaries(inputs, tmp_path, record):
    (inputs / 'venues.json').write_text(json.dumps({'_readme': '광고'}))
    (inputs / 'venues_en.json').write_text(json.dumps(record, ensure_ascii=False))
    assert Q.public_input_review(tmp_path) == {}


@pytest.mark.parametrize('raw,rule', [
    ('{"price_label":"per person","text":"광고"}', 'wording.advertising'),
    (r'{"text":"\uad11\uace0"}', 'wording.advertising'),
    ('{"@type":"Person"}', 'privacy.personal'),
    (r'{"@type":["Place","p\u0045rson"]}', 'privacy.personal'),
    ('{"birthDate":"neutral"}', 'privacy.personal'),
    ('{"homeAddress":"neutral"}', 'privacy.personal'),
    (r'{"national\u0049d":"neutral"}', 'privacy.personal'),
    ('{"text":"personal contact: neutral"}', 'privacy.personal'),
    ('{"text":"boost immunity"}', 'wording.health'),
    ('{"text":"google-analytics"}', 'resource.tracker'),
    ('{"text":"runport"}', 'wording.forbidden'),
])
def test_nested_input_rules(inputs, tmp_path, raw, rule):
    (inputs / 'venues.json').write_text(
        '{"_readme":"neutral","Sample":{"csv":"boxes","facts":[' + raw + ']}}')
    assert Q.public_input_review(tmp_path) == {rule: 1}


def test_input_rule_counts(inputs, tmp_path):
    (inputs / 'venues.json').write_text(json.dumps({
        '_readme': '광고', 'Sample': {'csv': 'boxes', '_readme': '광고',
                                             'facts': ['광고', {'birthDate': 'neutral'}]}}))
    (inputs / 'venues_en.json').write_text(json.dumps({'_readme': '광고'}))
    assert Q.public_input_review(tmp_path) == {'wording.advertising': 2, 'privacy.personal': 1}


@pytest.fixture
def quality_cli(inputs, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(B, 'DATA', tmp_path)
    monkeypatch.setattr(sys, 'path', sys.path.copy())
    monkeypatch.setattr(B, 'load', lambda today: ([], []))
    monkeypatch.setattr(B, 'CLOSED_ALL', {})
    monkeypatch.setattr(B, 'CLOSED_MONTH', {})
    monkeypatch.setattr(B, 'published_articles', lambda: [])
    monkeypatch.setattr(Q, 'feed_rows', lambda name: [])

    def run(status, *args):
        monkeypatch.setattr(sys, 'argv', ['check_quality.py', '--today', str(TODAY), *args])
        assert Q.main() == status
        output = capsys.readouterr()
        assert not output.err
        return json.loads(output.out)
    return run


@pytest.mark.parametrize('kind', ['email', 'phone'])
@pytest.mark.parametrize('escaped', [False, True])
def test_input_contact_advisory(inputs, quality_cli, kind, escaped):
    if kind == 'email':
        value = 'fixture' + chr(64) + 'example.invalid'
        char = chr(64)
    else:
        value = '010-' + '2' * 4 + '-' + '3' * 4
        char = '2'
    raw = json.dumps({'nested': [{'text': value}]})
    if escaped:
        raw = raw.replace(char, r'\u%04x' % ord(char))
    (inputs / 'venues_en.json').write_text(raw)
    assert quality_cli(0) == {'as_of': str(TODAY), 'input_review': {'contact.' + kind: 1},
                              'content': {'counts': {}, 'issues': [], 'effective_schedule': []}}


@pytest.mark.parametrize('raw', [
    b'{"fixture": broken}', b'{"fixture":1,"fixture":2}',
    b'[{"fixture":1,"fixture":2}]', b'"\xff"',
])
def test_invalid_json_is_redacted(inputs, quality_cli, raw):
    (inputs / 'venues_en.json').write_bytes(raw)
    assert quality_cli(1) == {'as_of': str(TODAY), 'invalid_inputs': True}


def test_quality_cli_editorial_and_release_status(quality_cli, monkeypatch, tmp_path):
    monkeypatch.setattr(B, 'CLOSED_MONTH', {'month': '2020-01', 'items': [{}]})
    report = quality_cli(0)
    assert report['content']['counts'] == {'refresh_calendar': 1}
    assert report['input_review'] == {} and 'release' not in report
    assert quality_cli(1, '--dist', str(tmp_path))['release']['errors'] == {'invalid_release': 1}


def test_quality_without_site_packages():
    result = subprocess.run([sys.executable, '-E', '-S', 'site/check_quality.py'],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, check=True)
    report = json.loads(result.stdout)
    assert report['content'] and 'invalid_inputs' not in report and 'release' not in report


def test_missing_playwright(monkeypatch, capsys, tmp_path):
    monkeypatch.setitem(sys.modules, 'playwright.sync_api', None)
    monkeypatch.setattr(sys, 'argv', ['check_mobile.py', '--dist', str(tmp_path)])
    assert check_mobile.main() == 2
    assert json.loads(capsys.readouterr().out) == {'error': 'playwright_unavailable'}


def test_public_input_review_scans_only_projected_csv_data(tmp_path):
    content = tmp_path / 'site/content'
    content.mkdir(parents=True)
    (content / 'venues.json').write_text(json.dumps({'Sample': {'csv': 'boxes'}}))
    (content / 'events.json').write_text('{}')
    (tmp_path / 'events.csv').write_text('name\n')
    (tmp_path / 'saunas.csv').write_text('name\n')
    field = 'fixture' + chr(64) + 'example.invalid'
    (tmp_path / 'boxes.csv').write_text(f'name,website,private\nOther,{field},\nSample,,{field}\n')
    assert Q.public_input_review(tmp_path) == {}
    (tmp_path / 'boxes.csv').write_text(f'name,website\nSample,{field}\n')
    (content / 'venues_en.json').write_text(json.dumps({'sample': {'title': field}}))
    assert Q.public_input_review(tmp_path) == {'contact.email': 2}


def test_release_check_rejects_unrelated_directories(tmp_path, monkeypatch):
    monkeypatch.setattr(Q.manifest, 'artifact_manifest', lambda *_: pytest.fail('unexpected digest'))
    assert Q.release_report(tmp_path)['errors'] == {'invalid_release': 1}


def test_mobile_finder_matches_exact_url_and_all_restored_cards():
    url = check_mobile.ORIGIN + '/finder/?sunday=unk&price=1&type=sauna'
    args = check_mobile.FILTERS, ['alpha', 'beta']
    assert check_mobile.finder_matches(url, *args, ['beta', 'alpha'])
    for visible in ([], ['alpha'], ['alpha', 'alpha'], ['alpha', 'beta', 'gamma']):
        assert not check_mobile.finder_matches(url, *args, visible)
    for changed in (url + '&q=old', url + '&price=1', url.replace('unk', 'yes')):
        assert not check_mobile.finder_matches(changed, *args, ['alpha', 'beta'])
    assert check_mobile.finder_matches(check_mobile.ORIGIN + '/finder/?q=Seoul++sauna',
                                       {'q': check_mobile.QUERY}, ['alpha'], ['alpha'])


def test_creator_verification_date_in_report():
    creator = dict(id='runner', display_name='Runner', handle='@runner', platform='other',
                   focus=['run'], profile_url='https://example.org/runner', verified_on=str(TODAY))
    future = dict(creator, id='future', verified_on=str(TODAY + dt.timedelta(days=1)))
    report = Q.content_report(TODAY, [], [], closures={}, month={}, feed=[],
                              creators=[creator, future], articles=[])
    assert report['issues'] == [{'kind': 'creator', 'slug': None, 'reason': 'invalid_record'}]


GUIDE_SLUGS = ('tattoo-friendly-saunas-korea', 'hotel-saunas-korea-non-guests',
               'crossfit-hyrox-drop-in-korea', 'closed-days-korea')


def guide_section(markup):
    sec = re.search(
        r'<section class="guide-table" data-denominator="(\d+)" data-confirmed="(\d+)" '
        r'data-unconfirmed="(\d+)" data-pending="(\d+)">', markup)
    return [int(x) for x in sec.groups()] if sec else None


@pytest.fixture
def guide_pages(monkeypatch):
    venues = [
        venue('tattoo-ban', 'Seoul'),
        venue('tattoo-cover', 'Busan'),
        venue('tattoo-allow', 'Jeju'),
        venue('tattoo-private', 'Seoul'),
        venue('tattoo-reply', 'Seoul'),
        venue('tattoo-missing', 'Busan'),
    ]
    monkeypatch.setattr(B, 'FOREIGNER', {
        'tattoo-ban': {'tattoo': 'No entry with tattoos.', 'dropin': 'No. Hotel guests only.'},
        'tattoo-cover': {'tattoo': 'Tattoos 15cm or larger must be covered with a patch.', 'dropin': 'Yes, walk-in rate listed.'},
        'tattoo-allow': {'tattoo': 'Tattoos are allowed.', 'dropin': 'No. Hotel guests only.'},
        'tattoo-private': {'tattoo': 'Private room format (no shared bath exposure; no tattoo restriction stated).', 'dropin': 'Not confirmed'},
        'tattoo-reply': {'tattoo': 'Only tattoos within hand size are admitted (venue reply, 2026-12-03).', 'dropin': 'Not confirmed'},
        'tattoo-missing': {'dropin': 'No. Hotel guests only.'},
    })
    monkeypatch.setattr(B, 'CLOSED_ALL', {})
    monkeypatch.setattr(B, 'CLOSED_MONTH', {})
    monkeypatch.setattr(B, 'ARTICLES', [])
    for key in ('ARCHIVE', 'AERIAL'):
        monkeypatch.setattr(B, key, [])
    result = B.Site(TODAY, True)
    B.build(result, venues, [], TODAY)
    return result


@pytest.fixture
def bilingual(monkeypatch):
    venues = [venue('alpha', 'Seoul'), venue('beta', 'Busan'), venue('gamma', 'Seoul', box=True)]
    monkeypatch.setattr(B, 'ARTICLES', [])
    monkeypatch.setattr(B, 'FOREIGNER', {})
    monkeypatch.setattr(B, 'CLOSED_ALL', {})
    monkeypatch.setattr(B, 'CLOSED_MONTH', {})
    for key in ('ARCHIVE', 'AERIAL'):
        monkeypatch.setattr(B, key, [])
    site = B.Site(TODAY, True)
    B.build(site, venues, [], TODAY)
    B.LC.set_lang('ko')
    site.lang = 'ko'
    B.build(site, B.localize_venues(venues), [], TODAY)
    B.LC.set_lang('en')
    return site


def test_guide_partition_and_buckets(guide_pages):
    page = guide_pages.pages['/guides/tattoo-friendly-saunas-korea/']
    d, c, u, p = guide_section(page)
    assert [d, c, u, p] == [6, 3, 1, 2]
    assert c + u + p == d
    # 금지/가림 조건/명시적 허용 stay separate in the rendered rows.
    assert 'Prohibited' in page and 'Must be covered' in page and 'Explicitly allowed' in page
    # private-room / "no … restriction stated" wording lands in 미확인, never 허용.
    private_row = re.search(r'<tr><th><a href="[^"]*tattoo-private[^"]*">.*?</tr>', page, re.S).group(0)
    assert 'Unconfirmed' in private_row and 'Explicitly allowed' not in private_row
    # venue-reply wording is pending and never rendered.
    assert 'venue reply' not in page and 'tattoo-reply' not in page


@pytest.mark.parametrize('prefix', ['', '/ko'])
def test_guide_sections_satisfy_partition_invariant(bilingual, prefix):
    for slug in GUIDE_SLUGS:
        page = bilingual.pages[prefix + '/guides/' + slug + '/']
        sec = guide_section(page)
        assert sec is not None, slug
        d, c, u, p = sec
        assert c + u + p == d


def test_empty_scope_guide_is_not_an_error(monkeypatch):
    box = venue('only-box', 'Seoul', box=True)
    monkeypatch.setattr(B, 'FOREIGNER', {})
    monkeypatch.setattr(B, 'CLOSED_ALL', {})
    monkeypatch.setattr(B, 'CLOSED_MONTH', {})
    monkeypatch.setattr(B, 'ARTICLES', [])
    for key in ('ARCHIVE', 'AERIAL'):
        monkeypatch.setattr(B, key, [])
    result = B.Site(TODAY, True)
    B.build(result, [box], [], TODAY)
    page = result.pages['/guides/tattoo-friendly-saunas-korea/']
    assert guide_section(page) == [0, 0, 0, 0]
    assert 'No venues in this category are listed yet.' in page


@pytest.mark.parametrize('prefix', ['', '/ko'])
def test_guide_links_resolve_and_use_language_prefix(bilingual, prefix):
    for slug in GUIDE_SLUGS:
        page = bilingual.pages[prefix + '/guides/' + slug + '/']
        main = re.search(r'<main\b[^>]*>(.*?)</main>', page, re.S)[1]
        for href in re.findall(r'href="([^"]+)"', main):
            if href.startswith(('http', 'mailto:', '#')):
                continue
            path = href.split('#', 1)[0].split('?', 1)[0] or '/'
            target = path if path.endswith('/') else path + '/'
            assert target in bilingual.pages, (slug, href)
            if prefix:
                assert target == '/ko/' or target.startswith('/ko/'), (slug, href)
            else:
                assert not target.startswith('/ko/'), (slug, href)


def test_guide_more_guides_never_self_links(rendered):
    for slug in GUIDE_SLUGS:
        route = '/guides/' + slug + '/'
        main = re.search(r'<main\b[^>]*>(.*?)</main>', rendered.pages[route], re.S)[1]
        assert f'href="{route}"' not in main


@pytest.mark.parametrize('prefix', ['', '/ko'])
def test_guide_metadata_is_webpage_matching_h1(bilingual, prefix):
    for slug in GUIDE_SLUGS:
        route = prefix + '/guides/' + slug + '/'
        page = Q.Page(bilingual.pages[route])
        node, = [json.loads(raw) for raw in page.fields['script']]
        assert node['@type'] == 'WebPage'
        assert node['name'] == page.one('h1')
        forbidden = {'offer', 'price', 'pricerange', 'openinghours', 'aggregaterating',
                     'telephone', 'email', 'rating', 'address'}
        assert forbidden.isdisjoint(metadata_keys(node))


def test_guide_bodies_have_no_unverified_prices(guide_pages):
    for slug in GUIDE_SLUGS:
        assert '₩' not in guide_pages.pages['/guides/' + slug + '/']
