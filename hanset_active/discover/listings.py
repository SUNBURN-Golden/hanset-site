"""Worldwide listing sites are not a venue's own site.

A "known site" sitemap is walked because some venue's website points at that
domain.  When the website is really a listing page on a worldwide directory,
OTA or travel blog (e.g. ``/gyms/<slug>`` on a CrossFit list or
``/<city>/<slug>`` on a sauna finder), the walk records every venue on earth as
an official, single-venue seed.  A venue's own domain never names dozens of
foreign venues, so such domains lose official ownership: foreign entries are
rejected (``foreign_listing``) and Korean entries stay as third-party source
claims.
"""
import json
import re
from urllib.parse import unquote

from . import checkpoints
from .candidates import name_key
from ..util.urls import registrable_domain

# Distinct non-Korean venue names a single domain may carry before it is
# treated as a listing site rather than a venue's own site.
FOREIGN_NAME_LIMIT = 25
REJECT_REASON = 'foreign_listing'

_KOREA = re.compile(r'대한민국|한국|서울|부산|대구|인천|광주|대전|울산|세종|경기|강원|충북|충남|전북|전남|경북|경남|제주|'
                    r'[가-힣]{2,}(?:시|군|구|동|읍|면|로|길)\b|'
                    r'\b(?:korea|kor|seoul|busan|daegu|incheon|gwangju|daejeon|ulsan|sejong|gyeonggi|gangwon|'
                    r'chungcheong|jeolla|jeonbuk|jeonnam|gyeongsang|jeju|suwon|goyang|seongnam|bundang|'
                    r'gangnam|hongdae|itaewon|mapo|songdo|haeundae)\b', re.I)


def korean(name, address, url):
    return bool(_KOREA.search(' '.join((name or '', address or '', unquote(url or '')))))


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


def refresh(db, clock):
    """Detect and demote listing domains; returns the remembered domain set."""
    with db:
        found = detect(db) | known(db)
        demote(db, found, clock)
    return found
