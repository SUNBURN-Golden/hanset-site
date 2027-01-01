"""Read-only checks on a release directory and the current public input files.

Requires Python 3.11+, repository modules and Asia/Seoul timezone data.
Input review reports only rule identifiers and aggregate counts.
"""
import argparse
from collections import Counter, defaultdict
import csv
import datetime as dt
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import build_site as site
import release_artifact as artifact
import release_manifest as manifest


class Page(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.fields = defaultdict(list)
        self.recording = None
        self.cards = []
        self.images = []
        self.feed(markup)
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'meta':
            key = (a.get('property') or a.get('name') or '').lower()
            self.fields[key].append(a.get('content') or '')
        elif tag == 'link' and 'canonical' in (a.get('rel') or '').lower().split():
            self.fields['canonical'].append(a.get('href'))
        elif tag in ('title', 'h1') or (tag == 'script' and a.get('type') == 'application/ld+json'):
            self.recording = tag
            self.fields[tag].append('')
        elif tag == 'article' and 'data-slug' in a:
            self.cards.append(a['data-slug'])
        elif tag == 'img':
            self.images.append(a.get('src'))

    def handle_data(self, text):
        if self.recording:
            self.fields[self.recording][-1] += text

    def handle_endtag(self, tag):
        if self.recording == tag:
            self.recording = None

    def one(self, key):
        values = self.fields[key]
        return values[0] if len(values) == 1 else None


def _unique_pairs(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def route_lang(route):
    if route == '/ko/' or route.startswith('/ko/'):
        return 'ko', '/' if route == '/ko/' else route[3:]
    return 'en', route


def schema_valid(page, route, urls):
    """Exact field sets prevent unexpected facts in nested objects, too."""
    lang, inner = route_lang(route)
    prefix = '/ko' if lang == 'ko' else ''
    brand = '한셋' if lang == 'ko' else site.BRAND_EN
    finder_label = '드롭인 · 사우나 찾기' if lang == 'ko' else site.FINDER_LABEL
    magazine = '매거진' if lang == 'ko' else 'Magazine'
    home = prefix + '/'
    url = site.SITE_URL + route
    publisher = {'@type': 'Organization', 'name': brand, 'url': site.SITE_URL + '/'}
    title, parent = page.one('h1'), None
    if inner == '/':
        node = {'@type': 'WebSite', 'name': brand, 'url': url,
                'publisher': {**publisher, 'email': 'hanset@soulbound.co.kr'}}
    elif inner == '/finder/':
        links = [f'{site.SITE_URL}{prefix}/finder/{slug}/' for slug in page.cards]
        if len(set(links)) != len(links) or set(links) != {
                u for u in urls if u.startswith(url) and u != url}:
            return False
        node = {'@type': 'ItemList', 'url': url, 'itemListElement': [
            {'@type': 'ListItem', 'position': i, 'url': link} for i, link in enumerate(links, 1)]}
    elif inner.startswith('/finder/'):
        node = {'@type': 'Place', 'name': title, 'url': url}
        parent = (finder_label, prefix + '/finder/')
    elif inner.startswith('/magazine/') and inner != '/magazine/':
        article = next((a for a in site.ARTICLES if inner == f"/magazine/{a['slug']}/"), None)
        if not article or article['date'] != page.one('article:published_time'):
            return False
        node = {'@type': 'Article', 'headline': title, 'url': url, 'image': page.one('og:image'),
                'datePublished': article['date'], 'dateModified': article.get('modified', article['date']),
                'publisher': publisher}
        parent = (magazine, prefix + '/magazine/')
    else:
        name = page.one('title') or ''
        node = {'@type': 'WebPage', 'name': name.removesuffix(' · ' + brand), 'url': url}
    expected = [node]
    if parent:
        expected.append({'@type': 'BreadcrumbList', 'itemListElement': [
            {'@type': 'ListItem', 'position': i, 'name': name, 'item': site.SITE_URL + path}
            for i, (name, path) in enumerate(((brand, home), parent, (title, route)), 1)]})
    try:
        data = [json.loads(raw, object_pairs_hook=_unique_pairs) for raw in page.fields['script']]
        expected = [{'@context': 'https://schema.org', **node} for node in expected]
        return manifest.canonical(data) == manifest.canonical(expected)
    except (ValueError, RecursionError, UnicodeError):
        return False


_GUIDE_ROUTE = re.compile(r'^/(?:ko/)?guides/[a-z0-9-]+/$')
_DETAIL_ROUTE = re.compile(r'^/(?:ko/)?finder/[a-z0-9-]+/$')


def _guide_link_errors(href, route, routes, lang):
    errors = Counter()
    if href.startswith(('http://', 'https://', 'mailto:', '#')):
        return errors
    path = href.split('#', 1)[0].split('?', 1)[0] or '/'
    if path.startswith('/assets/') or path == '/favicon.svg' or not path.startswith('/'):
        return errors
    target = path if path.endswith('/') else path + '/'
    if target == route:
        errors['guide_self_link'] += 1
    if target not in routes:
        errors['guide_broken_link'] += 1
    if lang == 'ko':
        if not (target == '/ko/' or target.startswith('/ko/')):
            errors['guide_lang'] += 1
    elif target.startswith('/ko/'):
        errors['guide_lang'] += 1
    return errors


def guide_release_check(dist, routes, files):
    """Guide-specific release gate: one denominator section per page with C+U+P==D,
    content links that resolve, never self-link and stay on the page's language."""
    errors = Counter()
    for route in sorted(r for r in routes if _GUIDE_ROUTE.fullmatch(r)):
        markup = (dist / routes[route]).read_text(encoding='utf-8')
        lang, _ = route_lang(route)
        sections = re.findall(
            r'<section class="guide-table" data-denominator="(\d+)" data-confirmed="(\d+)" '
            r'data-unconfirmed="(\d+)" data-pending="(\d+)">', markup)
        if len(sections) != 1:
            errors['guide_denominator'] += 1
        else:
            d, c, u, p = (int(x) for x in sections[0])
            if c + u + p != d:
                errors['guide_denominator'] += 1
        main = re.search(r'<main\b[^>]*>(.*?)</main>', markup, re.S)
        if main:
            for href in re.findall(r'href="([^"]+)"', main[1]):
                errors.update(_guide_link_errors(href, route, routes, lang))
    for route, name in routes.items():
        if not _DETAIL_ROUTE.fullmatch(route):
            continue
        markup = (dist / name).read_text(encoding='utf-8')
        lang, _ = route_lang(route)
        block = re.search(r'<section class="related-guides">(.*?)</section>', markup, re.S)
        if block:
            for href in re.findall(r'href="([^"]+)"', block[1]):
                errors.update(_guide_link_errors(href, route, routes, lang))
    return errors


def release_report(dist):
    errors = Counter()
    result = {'pages': 0, 'errors': errors}
    try:
        # Avoid digesting unrelated directories or an accidental credentials
        # file. release_manifest hashes every file in a supplied tree.
        if (dist.is_symlink() or not all((dist / name).is_file() for name in
                ('index.html', 'robots.txt', 'sitemap.xml', '404.html', artifact.VERIFICATION))
                or any(p.is_symlink() or (p.is_file() and p.name not in {'_headers', '_redirects'}
                       and p.suffix.lower() not in site.LEAK_SUFFIXES | {'.webp', '.png', '.woff2'})
                       for p in dist.rglob('*'))):
            raise ValueError
        files = manifest.artifact_manifest(dist, '0' * 64)
        artifact.release_shape(dist, files)
        if (dist / 'robots.txt').read_text().splitlines() != [
                'User-agent: *', 'Allow: /', 'Sitemap: ' + site.SITE_URL + '/sitemap.xml']:
            errors['robots'] += 1
        urls = {node.text for node in ElementTree.parse(dist / 'sitemap.xml').findall('.//{*}loc')}
        # The post-signup confirmation page has always been private.
        routes = {'/' + name.removesuffix('index.html'): name for name in files['pages']
                  if name not in ('404.html', artifact.VERIFICATION, 'join/welcome/index.html',
                                  'ko/join/welcome/index.html')}
        if urls != {site.SITE_URL + route for route in routes}:
            errors['sitemap_coverage'] += 1
        titles, descriptions = set(), set()
        for route, name in routes.items():
            page = Page((dist / name).read_text(encoding='utf-8'))
            result['pages'] += 1
            if page.one('canonical') != site.SITE_URL + route:
                errors['canonical'] += 1
            markup = (dist / name).read_text(encoding='utf-8')
            lang, inner = route_lang(route)
            if f'<html lang="{lang}">' not in markup:
                errors['html_lang'] += 1
            en = site.SITE_URL + (inner if inner != '/' else '/')
            ko = site.SITE_URL + ('/ko/' if inner == '/' else '/ko' + inner)
            if (f'hreflang="en" href="{en}"' not in markup or f'hreflang="ko" href="{ko}"' not in markup
                    or f'hreflang="x-default" href="{en}"' not in markup):
                errors['hreflang'] += 1
            if any(re.search(r'\b(noindex|none)\b', value, re.I)
                   for key in ('robots', 'googlebot') for value in page.fields[key]):
                errors['noindex'] += 1
            title, desc = page.one('title'), page.one('description')
            if not title or not desc or title in titles or desc in descriptions or not page.one('h1'):
                errors['headings'] += 1
            titles.add(title)
            descriptions.add(desc)
            article = inner.startswith('/magazine/') and inner != '/magazine/'
            image = next((src for src in page.images if src and src.startswith(
                ('/assets/img/magazine/', '/assets/venue-sketch/')) and
                src[1:] in files['artifacts']), site.DEFAULT_IMAGE) if (
                    article or (inner.startswith('/finder/') and inner != '/finder/')) else site.DEFAULT_IMAGE
            if (page.one('og:url') != site.SITE_URL + route or page.one('og:title') != title
                    or page.one('og:description') != desc or not page.one('og:image:alt')
                    or page.one('og:type') != ('article' if article else 'website')
                    or page.one('og:image') != site.SITE_URL + image or image[1:] not in files['artifacts']):
                errors['open_graph'] += 1
            if not schema_valid(page, route, urls):
                errors['json_ld'] += 1
        errors.update(guide_release_check(dist, routes, files))
        for _, rule in site.leak_check(dist):
            errors[rule] += 1
    except (OSError, ValueError, manifest.GateError, ElementTree.ParseError):
        errors['invalid_release'] += 1
    return result


def _scan_json_input(check, value):
    """Keep JSON delimiters out of prose while retaining structured privacy checks."""
    if isinstance(value, dict):
        for key, item in value.items():
            check.words(key)
            if key == '@type':
                types = item if isinstance(item, list) else [item]
                if any(isinstance(t, str) and t.casefold() == 'person' for t in types):
                    check.rules.add('privacy.personal')
            _scan_json_input(check, item)
    elif isinstance(value, list):
        for item in value:
            _scan_json_input(check, item)
    elif isinstance(value, str):
        check.words(value)


def public_input_review(root):
    """Scan public JSON and just the CSV fields/rows in the release projection."""
    findings = Counter()
    for name in manifest.PUBLIC_JSON:
        path = root / name
        if not path.is_file():
            continue
        check = site._LeakScanner(name)
        data = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_pairs)
        if name == 'site/content/venues.json' and isinstance(data, dict):
            data.pop('_readme', None)  # Unpublished editorial guidance.
        _scan_json_input(check, data)
        findings.update(check.rules)
    venues = manifest.read_json(root / 'site/content/venues.json')
    events = manifest.read_json(root / 'site/content/events.json')
    for name, fields in manifest.CSV_FIELDS.items():
        selected = {key for key, value in (events if name == 'events.csv' else venues).items()
                    if not key.startswith('_') and (name == 'events.csv' or value['csv'] + '.csv' == name)}
        with (root / name).open(encoding='utf-8-sig', newline='') as stream:
            for row in csv.DictReader(stream):
                if row['name'] not in selected:
                    continue
                check = site._LeakScanner(name)
                for key in fields:
                    check.words(row.get(key) or '')
                findings.update(check.rules)
    return findings


def content_report(today, venues, events, *, closures, month, feed, creators, articles):
    from hanset_active.collect.shared_hosts import excluded_host

    issues = []
    def flag(kind, key, reason):
        # Neither source URLs nor unconstrained identifiers enter the report.
        safe = key if (isinstance(key, str) and manifest.SLUG.fullmatch(key)
                       and len(key) <= 64 and not site.LEAK_PHONE.search(key)
                       and not site.VF.PHONE.search(key) and not site.LEAK_PRIVATE.search(key)) else None
        issues.append({'kind': kind, 'slug': safe, 'reason': reason})

    def age(kind, key, checked):
        if not checked or checked > today:
            flag(kind, key, 'invalid_check_date')
        elif site.is_outdated(checked, today):
            flag(kind, key, 'outdated')
        elif (today - checked).days >= site.STALE_DAYS - 14:
            flag(kind, key, 'due_soon')

    def review(kind, key, url):
        host = manifest.web_host(url)
        if not host or excluded_host(host):
            flag(kind, key, 'review_source')

    for venue in venues:
        key = venue['slug']
        age('venue', key, venue['last_verified'])
        if venue['website'] and 'map.naver.com' not in venue['website']:
            review('official_button', key, venue['website'])
        if venue['sunday'] != 'unk':
            review('sunday', key, venue['sunday_evidence'].source_url)
        for label, value in venue['facts']:
            if site.price_or_schedule(label, value):
                evidence = venue.get('c', {}).get('price_hours_evidence', {})
                if site.claim_scope(label, value) in ('admission', 'scrub', 'hours'):
                    period = site.effective_period(label, value, structured=evidence.get(label) if isinstance(evidence, dict) else None)
                    if period.fail_closed or (period.source in ('structured', 'key') and not site.period_is_current(period, today)):
                        flag('price_or_hours', key, 'expired_price_or_hours:' + label)
                    elif period.review:
                        flag('price_or_hours', key, 'review_effective_period:' + label + ':' + period.review)
                for part in site.publication_clauses(label, value):
                    claim = site.resolve_publication(venue, label, part, today)
                    if claim:
                        review('price_or_hours', key, claim.source_url)
    for key, closure in closures.items():
        if not site.closure_is_active(closure, today):
            flag('closure', key, 'expired_or_invalid')
        else:
            review('closure', key, closure['url'])
            age('closure', key, site.parse_evidence_date(closure.get('checked')))
    if month.get('items') and month.get('month') != today.strftime('%Y-%m'):
        flag('closure_month', None, 'refresh_calendar')
    for event in events:
        key = event['slug']
        if event['end'] < today:
            flag('event', key, 'ended')
        else:
            age('event', key, event['last_verified'])
            review('event', key, event['url'])
    for kind, entries, validator in [('feed', feed, site.VF.validate_event),
                                     ('creator', creators, site.VF.validate_creator)]:
        for row in entries:
            item, error = validator(row, today)
            if error:
                flag(kind, None, 'ended' if error == 'past' else 'invalid_record')
            else:
                age(kind, item['id'], item['verified_on'])
    for article in articles:
        changed = manifest.iso_date(article.get('modified', article['date']))
        if not changed or changed > today or (today - changed).days > site.STALE_DAYS:
            flag('article', article['slug'], 'review_date')
    effective_schedule = []
    for entry in site.effective_change_schedule(venues, today):
        reason = entry['reason'] if entry['kind'] == 'schedule' else 'review-' + entry['reason']
        effective_schedule.append({'slug': entry['slug'], 'key': entry['key'],
                                   'change_date': entry['change_date'], 'reason': reason})
    return {'counts': Counter(i['reason'] for i in issues), 'issues': issues,
            'effective_schedule': effective_schedule}


def feed_rows(name):
    path = site.VERIFIED / (name + '.json')
    if not path.exists():
        return []
    data = manifest.read_json(path)
    if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get(name), list):
        raise ValueError
    return data[name]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--today', type=dt.date.fromisoformat,
                        default=dt.datetime.now(ZoneInfo('Asia/Seoul')).date())
    parser.add_argument('--dist', type=Path, help='Also check the release directory and emitted files')
    args = parser.parse_args()
    sys.path.insert(0, str(site.DATA))
    report = {'as_of': args.today.isoformat()}
    if args.dist:
        report['release'] = release_report(args.dist)
    try:
        report['input_review'] = public_input_review(site.DATA)
        venues, events, *_ = site.load(args.today)
        report['content'] = content_report(
            args.today, venues, events, closures=site.CLOSED_ALL, month=site.CLOSED_MONTH,
            feed=feed_rows('events'), creators=feed_rows('creators'), articles=site.published_articles())
    except (OSError, ValueError, TypeError, KeyError, RecursionError, SystemExit):
        report['invalid_inputs'] = True
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return int(bool(report.get('invalid_inputs') or report.get('release', {}).get('errors')))


if __name__ == '__main__':
    sys.exit(main())
