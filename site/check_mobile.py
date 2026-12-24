"""Offline browser smoke test for a local --release output. Requires Playwright."""
import argparse
import json
from pathlib import Path
import re
import sys
from urllib.parse import parse_qs, unquote, urlsplit

ORIGIN = 'https://release.test'
VIEWPORTS = [(360, 800), (390, 844), (1280, 900)]
QUERY = 'Seoul  sauna'
FILTERS = {'type': 'sauna', 'price': '1', 'sunday': 'unk'}


def local_asset(dist, url):
    parsed = urlsplit(url)
    if (parsed.scheme, parsed.netloc) != ('https', 'release.test'):
        return None
    name = unquote(parsed.path).lstrip('/')
    if parsed.path.endswith('/'):
        name += 'index.html'
    path = (dist / name).resolve()
    if (not path.is_relative_to(dist) or not path.is_file()
            or path.suffix not in {'.html', '.css', '.js', '.woff2', '.svg', '.webp', '.png'}):
        return None
    return path


def inspect(page, errors):
    page.evaluate('async () => { await document.fonts.ready; }')
    if page.evaluate('''() => document.documentElement.scrollWidth > innerWidth ||
        [...document.querySelectorAll('h1, .venue-card, .card-body h3, .price-evidence, .home-ill-link, .search-records a, summary')]
          .some(el => {
          if (!el.clientWidth) return false;
          const css = getComputedStyle(el);
          // Only flag overflow the element actually clips; with overflow visible
          // (e.g. a display heading whose line box rounds past clientHeight)
          // the text is still fully painted.
          return (css.overflowX !== 'visible' && el.scrollWidth > el.clientWidth + 1) ||
                 (css.overflowY !== 'visible' && el.scrollHeight > el.clientHeight + 1);
        })'''):
        errors.add('clipped_text')


def finder_matches(url, params, expected, visible, finder='/finder/'):
    parts = urlsplit(url)
    return (parts.scheme == 'https' and parts.netloc == 'release.test' and parts.path == finder
            and parse_qs(parts.query, keep_blank_values=True) == {k: [v] for k, v in params.items()}
            and sorted(expected) == sorted(visible))


def visible_slugs(page):
    return page.locator('#finder-list .venue-card:visible').evaluate_all(
        'cards => cards.map(card => card.dataset.slug)')


def exercise(page, width, errors, prefix=''):
    home = prefix + '/'
    finder = prefix + '/finder/'
    page.goto(ORIGIN + home)
    inspect(page, errors)
    widths = page.locator('.home-ill-link img').evaluate_all(
        'images => images.map(img => img.getBoundingClientRect().width)')
    if (page.locator('main > .home-illustrations:last-child').count() != 1
            or not widths or any(w <= 0 or (width < 720 and w > 90) for w in widths)):
        errors.add('illustrations')
    page.locator('#home-q').fill(QUERY)
    inspect(page, errors)
    slugs = page.locator('.search-records li:visible a').evaluate_all(
        "links => links.map(a => a.pathname.split('/').filter(Boolean).pop())")
    page.locator('#open-finder').click()
    page.wait_for_url(re.compile(re.escape(ORIGIN + finder) + r'(?:\?.*)?$'))
    if (not slugs or page.locator('#f-q').input_value() != QUERY
            or not finder_matches(page.url, {'q': QUERY}, slugs, visible_slugs(page), finder)):
        errors.add('search_mismatch')
    # Derive the exact set from all cards, including hidden ones. Checking
    # only the attributes of visible cards would miss dropped matches.
    selector = '#finder-list .venue-card' + ''.join(f'[data-{k}="{v}"]' for k, v in FILTERS.items())
    expected = page.locator(selector).evaluate_all('cards => cards.map(card => card.dataset.slug)')
    page.locator('#f-q').fill('')
    page.locator('[data-seg="type"] [data-v="sauna"]').click()
    page.locator('.more-filters summary').click()
    page.locator('#f-price').check()
    page.locator('#f-sunday').select_option('unk')
    inspect(page, errors)
    if not finder_matches(page.url, FILTERS, expected, visible_slugs(page), finder):
        errors.add('filters')
        return
    if not expected:
        errors.add('missing_detail_fixture')
        return
    saved = page.url
    page.locator('#finder-list .venue-card:visible h3 a').first.click()
    page.wait_for_url(ORIGIN + finder + expected[0] + '/')
    page.locator('.detail h1').evaluate("h => h.textContent = '긴이름'.repeat(15) + 'LongName'.repeat(12)")
    page.locator('.pending-facts summary').click()
    inspect(page, errors)
    page.go_back()
    if (page.url != saved or not finder_matches(page.url, FILTERS, expected, visible_slugs(page), finder)
            or page.locator('#f-q').input_value() or not page.locator('#f-price').is_checked()
            or page.locator('#f-sunday').input_value() != 'unk'
            or page.locator('[data-v="sauna"]').get_attribute('aria-pressed') != 'true'):
        errors.add('history_restore')
    page.goto(ORIGIN + prefix + '/archive/')
    inspect(page, errors)


def inspect_guides(page, width, errors, prefix):
    for slug, count in [('tattoo-friendly-saunas-korea', 1), ('hotel-saunas-korea-non-guests', 1),
                        ('crossfit-hyrox-drop-in-korea', 2), ('closed-days-korea', 1)]:
        path = f'{prefix}/guides/{slug}/'
        page.goto(ORIGIN + path)
        inspect(page, errors)
        tables = page.locator('main table.facts')
        if tables.count() != count or not tables.evaluate_all("""(tables, mobile) => {
            const fits = (inner, outer) => inner.left >= outer.left - 1 && inner.right <= outer.right + 1 &&
                inner.top >= outer.top - 1 && inner.bottom <= outer.bottom + 1;
            return tables.every(table => {
                const bounds = table.getBoundingClientRect();
                if (bounds.left < 0 || bounds.right > innerWidth || !table.tHead) return false;
                const headers = [...table.tHead.rows[0].cells].map(cell => cell.getBoundingClientRect());
                return headers.length === 3 && [...table.rows].every(row => {
                    const cells = [...row.cells];
                    return cells.length === 3 && cells.every((cell, i) => {
                        const box = cell.getBoundingClientRect();
                        if (!box.width || !box.height || !fits(box, bounds)) return false;
                        const range = document.createRange();
                        range.selectNodeContents(cell);
                        if (![...range.getClientRects()].every(rect => fits(rect, box))) return false;
                        if (mobile) return !i || box.top >= cells[i - 1].getBoundingClientRect().bottom - 1;
                        return Math.abs(box.left - headers[i].left) <= 1 &&
                               Math.abs(box.right - headers[i].right) <= 1 &&
                               (!i || box.left >= headers[i - 1].right - 1);
                    });
                });
            });
        }""", width < 720):
            errors.add('guide_table:' + path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dist', required=True, type=Path)
    dist = parser.parse_args().dist.resolve()
    issues = {}
    try:
        from playwright.sync_api import sync_playwright, Error
    except ImportError:
        print(json.dumps({'error': 'playwright_unavailable'}))
        return 2
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=['--disable-background-networking', '--no-proxy-server'])
            for width, height in VIEWPORTS:
                errors = set()
                context = browser.new_context(viewport={'width': width, 'height': height}, offline=True,
                                              service_workers='block', reduced_motion='reduce')

                def serve(route):
                    asset = local_asset(dist, route.request.url)
                    if asset is None:
                        errors.add('unexpected_request')
                        route.abort()
                    else:
                        route.fulfill(path=asset)

                context.route('**/*', serve)
                page = context.new_page()
                page.set_default_timeout(5000)
                page.on('pageerror', lambda _: errors.add('script_error'))
                try:
                    for prefix in ('', '/ko'):
                        exercise(page, width, errors, prefix)
                        inspect_guides(page, width, errors, prefix)
                except (Error, TypeError):
                    errors.add('interaction_failed')
                context.close()
                issues[width] = sorted(errors)
            browser.close()
    except (Error, OSError):
        print(json.dumps({'error': 'browser_unavailable'}))
        return 2
    print(json.dumps(issues))
    return int(any(issues.values()))


if __name__ == '__main__':
    sys.exit(main())
