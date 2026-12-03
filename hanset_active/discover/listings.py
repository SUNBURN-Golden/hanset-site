"""Worldwide listing sites are not a venue's own site.

A "known site" sitemap is walked because some venue's website points at that
domain.  When the website is really a listing page on a worldwide directory,
OTA or travel blog (e.g. ``/gyms/<slug>`` on a CrossFit list or
``/<city>/<slug>`` on a sauna finder), the walk records every venue on earth as
an official, single-venue seed.  A venue's own domain never names dozens of
foreign venues, so such domains lose official ownership: foreign entries are
rejected (``foreign_listing``) and Korean entries stay as third-party source
claims.

Global brand sites are walked too, but only their Korean/default pages can be a
Korean venue's page: foreign-locale copies (``/en-vc/``, ``/zh-hant-cn/``,
``/fr/``) and shop pages (``/products/``, ``/collections/``) are never venue
pages.  Walks skip them and existing official seeds from them are demoted
(``non_venue_page``).
"""
import json
import re
from urllib.parse import unquote, urlsplit

from . import checkpoints
from .candidates import name_key
from ..util.urls import registrable_domain

# Distinct non-Korean venue names a single domain may carry before it is
# treated as a listing site rather than a venue's own site.
FOREIGN_NAME_LIMIT = 25
REJECT_REASON = 'foreign_listing'
NON_VENUE_REASON = 'non_venue_page'

_LANGS = frozenset('en ko ja zh fr de es it pt ru vi th id ms nl sv da fi nb nn no pl cs sk tr ar he hi uk ro hu el '
                   'bg hr sl sr lt lv et fa tl fil'.split())
# Path prefixes that are translations even without a region; ambiguous words
# (id, no, my ...) are excluded so ordinary paths are not mistaken for locales.
_FOREIGN_LANG_ONLY = frozenset('ja jp zh cn tw hk fr de es it pt ru vi th nl sv da fi pl cs tr ar he hi uk ro hu el'.split())
_LOCALE = re.compile(r'^([a-z]{2,3})(?:[-_]([a-z]{4}))?(?:[-_]([a-z]{2}))?$', re.I)
_COMMERCE = re.compile(r'/(?:products?|collections|cart|checkout)(?:/|$)', re.I)
_COMMERCE_SITEMAP = re.compile(r'(?:^|[/_-])(?:products?|collections)(?:[_-]|\.xml|$)', re.I)

_KOREA = re.compile(r'대한민국|한국|서울|부산|대구|인천|광주|대전|울산|세종|경기|강원|충북|충남|전북|전남|경북|경남|제주|'
                    r'[가-힣]{2,}(?:시|군|구|동|읍|면|로|길)\b|'
                    r'\b(?:korea|kor|seoul|busan|daegu|incheon|gwangju|daejeon|ulsan|sejong|gyeonggi|gangwon|'
                    r'chungcheong|jeolla|jeonbuk|jeonnam|gyeongsang|jeju|suwon|goyang|seongnam|bundang|'
                    r'gangnam|hongdae|itaewon|mapo|songdo|haeundae)\b', re.I)


def korean(name, address, url):
    return bool(_KOREA.search(' '.join((name or '', address or '', unquote(url or '')))))


def foreign_locale_path(path):
    """True when the first path segment is a non-Korean locale (``en-us``, ``zh-hant-cn``, ``ja``)."""
    first = unquote(path or '').lstrip('/').split('/', 1)[0]
    match = _LOCALE.match(first)
    if not match:
        return False
    lang, region = match.group(1).lower(), (match.group(3) or '').lower()
    if lang in ('ko', 'kr') or region == 'kr':
        return False
    if region:
        return lang in _LANGS
    return lang in _FOREIGN_LANG_ONLY


def commerce_path(path):
    """Shop product/collection/cart pages (and their sitemaps) are not venue pages."""
    path = unquote(path or '')
    return bool(_COMMERCE.search(path) or _COMMERCE_SITEMAP.search(path.rsplit('/', 1)[-1]))


def non_venue_path(path):
    return foreign_locale_path(path) or commerce_path(path)


def _region_locale_path(path):
    first = unquote(path or '').lstrip('/').split('/', 1)[0]
    match = _LOCALE.match(first)
    return bool(match and match.group(3) and foreign_locale_path(path))


def _official_rows(db, domain=None):
    hint = '%' + domain + '%' if domain else '%'
    for row in db.execute("""SELECT s.record_key, s.candidate_id, s.fetch_url, s.fields_json, c.name, c.address
                             FROM seed_candidate_sources s JOIN seed_candidates c ON c.id=s.candidate_id
                             WHERE s.official=1 AND s.fetch_url IS NOT NULL AND s.fetch_url LIKE ?""", (hint,)):
        row_domain = registrable_domain(row['fetch_url'])
        if domain is None or row_domain == domain:
            yield row_domain, row


def _page_name(row):
    try:
        return json.loads(row['fields_json']).get('name') or row['name']
    except (ValueError, AttributeError):
        return row['name']


def known(db):
    return set(checkpoints.load(db, 'sitemaps', 'listing_domains').get('domains', ()))


def detect(db, domain=None, *, limit=FOREIGN_NAME_LIMIT):
    """Domains whose official seed pages name more than ``limit`` foreign venues."""
    foreign = {}
    for row_domain, row in _official_rows(db, domain):
        page_name = _page_name(row)
        if row_domain and not korean(page_name, row['address'], row['fetch_url']):
            foreign.setdefault(row_domain, set()).add(name_key(page_name))
    return {key for key, names in foreign.items() if len(names) > limit}


def demote(db, domains, clock):
    """Inside the caller's transaction; returns the number of demoted source rows."""
    domains = set(domains)
    if not domains:
        return 0
    remembered = known(db)
    if not domains <= remembered:
        checkpoints.save(db, 'sitemaps', 'listing_domains', {'domains': sorted(remembered | domains)}, clock)
    rows = [row for row_domain, row in _official_rows(db) if row_domain in domains]
    touched = {}
    for row in rows:
        local = korean(_page_name(row), row['address'], row['fetch_url'])
        db.execute('''UPDATE seed_candidate_sources SET official=0, ownership_evidence=NULL,
                      label_status='source_claim', fetch_url=? WHERE record_key=?''',
                   (row['fetch_url'] if local else None, row['record_key']))
        touched[row['candidate_id']] = touched.get(row['candidate_id'], False) or local
    for cid, local in touched.items():
        db.execute('''UPDATE seed_candidates SET official_domain=NULL, single_venue=0
                      WHERE id=? AND NOT EXISTS (SELECT 1 FROM seed_candidate_sources
                      WHERE candidate_id=? AND official=1)''', (cid, cid))
        if not local:
            db.execute("""UPDATE seed_candidates SET status='rejected', reject_reason=?
                          WHERE id=? AND status IN ('new','resolved','promoted')
                          AND NOT EXISTS (SELECT 1 FROM seed_candidate_sources
                          WHERE candidate_id=? AND fetch_url IS NOT NULL)""", (REJECT_REASON, cid, cid))
    return len(rows)


def prune_non_venue_pages(db):
    """Inside the caller's transaction: demote official seeds taken from shop pages or
    foreign-region locale copies (``/en-vc/...``).  Rows stay auditable; returns the count."""
    rows = [row for _, row in _official_rows(db)
            if commerce_path(urlsplit(row['fetch_url']).path) or _region_locale_path(urlsplit(row['fetch_url']).path)]
    touched = set()
    for row in rows:
        db.execute('''UPDATE seed_candidate_sources SET official=0, ownership_evidence=NULL,
                      label_status='source_claim', fetch_url=NULL WHERE record_key=?''', (row['record_key'],))
        touched.add(row['candidate_id'])
    for cid in touched:
        db.execute('''UPDATE seed_candidates SET official_domain=NULL, single_venue=0
                      WHERE id=? AND NOT EXISTS (SELECT 1 FROM seed_candidate_sources
                      WHERE candidate_id=? AND official=1)''', (cid, cid))
        db.execute("""UPDATE seed_candidates SET status='rejected', reject_reason=?
                      WHERE id=? AND status IN ('new','resolved','promoted')
                      AND NOT EXISTS (SELECT 1 FROM seed_candidate_sources
                      WHERE candidate_id=? AND fetch_url IS NOT NULL)""", (NON_VENUE_REASON, cid, cid))
    return len(rows)


def refresh(db, clock):
    """Detect and demote listing domains and non-venue pages; returns the remembered domain set."""
    with db:
        found = detect(db) | known(db)
        demote(db, found, clock)
        prune_non_venue_pages(db)
    return found
