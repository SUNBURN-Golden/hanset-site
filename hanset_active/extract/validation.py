"""Check active evidence using only the transient fetched document."""
import json
import re
from urllib.parse import urlsplit
from functools import lru_cache

from ..db import deterministic_id
from ..util.followups import portal_domains as configured_portals
from ..util.urls import canonicalize, decoded_path, registrable_domain
from . import fields as field_rules


@lru_cache(maxsize=1)
def portals():
    return frozenset(configured_portals())


_EVIDENCE_FIELDS = set(('foreigner_policy tattoo_policy bath_composition hours closures price_day_pass '
                        'cold_bath_temp_c sauna_temp_c rapid_cold_plunge min_age access_policy').split())

def _policy_page(url, title=''):
    from urllib.parse import unquote
    return bool(re.search(r'privacy|policy|terms|약관|개인정보', unquote(urlsplit(url).path) + ' ' + title, re.I))


def _roundup_section(doc, url, quote):
    """Return the local section (or None for a non-roundup document)."""
    text = doc['text']
    headings = doc['structured'].get('headings', [])
    starts = {0}
    for heading in headings:
        starts.update(m.start() for m in re.finditer(r'(?m)^' + re.escape(heading) + r'$', text))
    labels = list(re.finditer(r'(?im)^.*?(?:영업시간|운영시간|opening hours)\s*[:：]', text))
    # Portals also use paragraph labels rather than semantic HTML headings.
    preceding = []
    for label in labels:
        prefix = text[:label.start()].rstrip()
        line = prefix.split('\n')[-1] if prefix else ''
        if line:
            preceding.append((len(prefix) - len(line), line))
    roundup = bool(re.search(r'editors-?picks|/list|best', urlsplit(url).path, re.I)) or len({line for _, line in preceding}) >= 2
    if not roundup:
        return None
    if len(starts) == 1:
        starts.update(offset for offset, _ in preceding)
    boundaries = sorted(starts) + [len(text)]
    # Reject ambiguous repeated quotes unless every occurrence belongs to the same section.
    locations = [m.start() for m in re.finditer(re.escape(quote), text)] if quote else []
    sections = {(a, b) for at in locations for a, b in zip(boundaries, boundaries[1:]) if a <= at < b}
    if len(sections) != 1:
        return ''
    a, b = sections.pop()
    return text[max(a, locations[0] - 600):b]


_GENERIC = {'gym', 'sauna', 'spa', 'hotel', 'crossfit', 'box', 'club', 'fitness', 'hyrox',
            '사우나', '스파', '호텔', '크로스핏', '헬스장'}
_VENUES = {'LocalBusiness', 'HealthClub', 'SportsActivityLocation', 'Hotel', 'DaySpa',
           'ExerciseGym', 'SportsClub', 'HealthAndBeautyBusiness', 'Place'}


def is_event(entity):
    kind = entity.get('@type', entity.get('kind'))
    kinds = kind if isinstance(kind, list) else [kind]
    return any(isinstance(k, str) and k.endswith('Event') for k in kinds)


def entities(doc, *, events=False):
    stack = list(doc.get('structured', {}).get('jsonld', [])) + list(doc.get('mentions', []))
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            stack.extend(item.values())
            kind = item.get('@type', item.get('kind'))
            kinds = kind if isinstance(kind, list) else [kind]
            if isinstance(item.get('name'), str) and (
                    any(isinstance(k, str) and k in _VENUES for k in kinds) or events and is_event(item)):
                yield item


def with_aliases(db, venue):
    return dict(venue, aliases=[r[0] for r in db.execute(
        'SELECT alias FROM venue_aliases WHERE venue_id=?', (venue['venue_id'],))])


def _words(text):
    return re.findall(r'[^\W_]+', (text or '').casefold())


def names(venue):
    row = dict(venue)
    for value in (row.get('name'), row.get('name_ko'), *row.get('aliases', ())):
        words = _words(value)
        if any(w not in _GENERIC for w in words) and len(''.join(words)) >= 2:
            yield words


def named(venue, text):
    return _matches_name(venue, ' '.join(_words(text)))


def _matches_name(venue, haystack):
    return any(words[0] in haystack and re.search(r'(?<!\w)' + ' *'.join(words) + r'(?!\w)', haystack)
               for words in names(venue))


def generic_route(url):
    return bool(re.search(r'/(?:discover|blog|guide|supplements|events)(?:/|$)', decoded_path(url)))


def _identity_fragments(doc, url, quote):
    if generic_route(url):
        return
    subjects = {e['name'] for e in entities(doc)}
    if subjects:
        if len(subjects) == 1:
            yield next(iter(subjects))
        return
    yield doc.get('title')
    yield doc.get('structured', {}).get('primary')
    yield from decoded_path(url).split('/')
    text = doc.get('text', '')
    if quote and quote in text:
        if text.count(quote) == 1:
            yield text.split(quote, 1)[0][-120:] + quote
        return
    for match in re.finditer(r'opening hours|day pass|영업시간|운영시간|이용요금', text, re.I):
        yield text[max(0, match.start()-120):match.end()]


def page_matcher(doc, url, quote=''):
    # Normalize once across candidates. A name cannot span two fragments.
    context = '|'.join(' '.join(_words(part)) for part in _identity_fragments(doc, url, quote) if part)

    def matches(venue):
        return bool(venue and dict(venue).get('state') != 'closed' and _matches_name(venue, context))

    return matches


def page_identity(doc, url, venue, quote=''):
    return page_matcher(doc, url, quote)(venue)


def eligible_host(url, profile=None):
    from ..collect.shared_hosts import excluded_host
    try:
        host = urlsplit(canonicalize(url)).hostname
        from ..util.source_policy import collection_denial
        return not collection_denial(url) and not excluded_host(host, profile=profile)
    except (ValueError, UnicodeError):
        return False


def ownership(url, venue, *, profile=None, listing=False):
    """Domain evidence only. Callers must separately establish page identity."""
    if listing or not venue or not eligible_host(url, profile) or generic_route(url):
        return False
    row = dict(venue)
    if row.get('state') == 'closed' or not list(names(row)):
        return False
    domain = registrable_domain(url)
    website = row.get('website')
    if website and eligible_host(website, profile) and domain == registrable_domain(website):
        return True
    label = ''.join(_words(domain.split('.')[0]))
    return label not in _GENERIC and any(
        label == ''.join(words) or label == ''.join(w for w in words if w not in _GENERIC)
        for words in names(row))


ACTIVE_VALIDATION_VERSION = 2


def stored_validation(db, observation):
    """Resolve the latest evidence decision without changing the original observation."""
    from ..util.source_policy import POLICY_VERSION, FOREIGN_CITY, collection_denial
    obs = dict(observation)
    try:
        saved = json.loads(obs.get('locator') or '{}').get('validation')
    except (AttributeError, TypeError, ValueError, RecursionError):
        return {'reason': 'validation_missing'}
    if saved is None:
        return None
    if (not isinstance(saved, dict) or type(saved.get('version')) is not int
            or saved['version'] not in (1, ACTIVE_VALIDATION_VERSION) or 'reason' not in saved
            or not isinstance(saved.get('evidence_hash'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', saved['evidence_hash'])):
        return {'reason': 'validation_missing'}
    if saved['reason']:
        return saved
    if saved['version'] == ACTIVE_VALIDATION_VERSION:
        if (saved.get('policy_version') != POLICY_VERSION or saved.get('country_status') not in ('domestic', 'unknown')
                or saved.get('document_kind') not in ('venue', 'other')
                or saved.get('attribution_status') != 'single_branch'
                or saved.get('branch_key_hash') != deterministic_id('branch', obs['venue_key'])):
            return dict(saved, reason='attribution_unconfirmed')
    elif obs.get('source_type') == 'own_site':
        # Version 1 proved only the quote. For a multi-property domain we
        # need a unique matching property path even when the blob is gone.
        venue = db.execute('SELECT website,city FROM venues WHERE venue_key=?', (obs['venue_key'],)).fetchone()
        url = obs['source_url']
        if venue and (FOREIGN_CITY.search(venue['city'] or '') or venue['website'] and
                (collection_denial(venue['website']) or not url
                 or registrable_domain(url) != registrable_domain(venue['website']))):
            return dict(saved, reason='attribution_unconfirmed')
        if url and not collection_denial(url):
            domain = registrable_domain(url)
            owners = [(key, decoded_path(site).rstrip('/')) for key, site in db.execute(
                      'SELECT venue_key,website FROM venues WHERE website IS NOT NULL')
                      if not collection_denial(site) and registrable_domain(site) == domain]
            path = decoded_path(url).rstrip('/') + '/'
            matches = [key for key, prefix in owners if prefix and path.startswith(prefix + '/')]
            if len(owners) > 1 and matches != [obs['venue_key']]:
                return dict(saved, reason='attribution_unconfirmed')
    return saved


def eligible_fact(db, obs, venue=None, *, profile=None):
    from ..discover import listings
    from ..source_revocations import denied
    url = obs['source_url']
    if denied(db, url):
        return False
    if (obs['label_status'] != 'fact' or obs['source_type'] != 'own_site' or not url
            or not eligible_host(url, profile) or generic_route(url)):
        return False
    if venue is not None and not ownership(url, venue, profile=profile):
        return False
    if (stored_validation(db, obs) or {}).get('reason'):
        return False
    if dict(obs).get('raw_id'):
        from ..util.source_policy import collection_denial
        raw = db.execute('SELECT url,canonical_url,parent_url FROM raw_documents WHERE raw_id=?',
                         (obs['raw_id'],)).fetchone()
        if raw and denied(db, *raw):
            return False
    domain = registrable_domain(url)
    return not listings.excluded(db, domain)


def page_verdict(obs, doc, url, content_type, venue, *, portal_domains=None, owned_attachment=False, profile=None):
    if portal_domains is None:
        portal_domains = configured_portals(profile) if profile else portals()
    path = urlsplit(url).path.lower()
    ct = (content_type or '').lower()
    if (not doc or doc.get('extractor') != 'ocr') and (
            any(t in ct for t in ('text/css', 'javascript', 'font', 'image'))
            or re.search(r'\.(css|js|mjs|woff2?|ttf|svg|png|jpe?g|gif|webp|ico)$', path)):
        return 'asset_document'
    if obs['field'] in ('hours', 'closures', 'price_day_pass') and (any(t in ct for t in ('rss', 'atom', 'xml')) or re.search(r'\.(xml|rss|atom)$|feed', path)):
        return 'feed_post_not_current'
    if doc is None:
        return 'raw_unavailable'
    if obs['field'] == 'website':
        value = json.loads(obs['value_json']) if obs['value_json'] else ''
        if not isinstance(value, str) or _policy_page(value) or registrable_domain(value) in portal_domains or _policy_page(url, doc['title']):
            return 'not_venue_website'
    if obs['field'] in ('hours', 'price_day_pass') and _policy_page(url, doc['title']):
        return 'policy_page'
    section = _roundup_section(doc, url, obs['quote'] or '')
    if section is not None:
        prefix = section.split(obs['quote'], 1)[0] if obs['quote'] else ''
        if not section or not venue or not named(venue, prefix + (obs['quote'] or '')):
            return 'roundup_other_section'
    attachment_scope = (owned_attachment and doc.get('extractor') in ('pdf', 'ocr')
                        and ownership(url, venue, profile=profile))
    if venue is not None and (generic_route(url) or (
            section is None and not attachment_scope and not page_identity(doc, url, venue, obs['quote']))):
        return 'off_topic_page'
    quote = obs['quote'] or ''
    if obs['field'] in ('foreigner_policy', 'tattoo_policy') and field_rules.USER_REVIEW.search(quote):
        return 'user_review_text'
    if obs['field'] == 'hours' and field_rules.BREAK_CUE.search(quote):
        value = json.loads(obs['value_json']) if obs['value_json'] else {}
        for m in re.finditer(r'\b\d{1,2}:\d{2}\s*[~–—-]\s*\d{1,2}:\d{2}', quote):
            hours = '-'.join(f'{int(h):02d}:{minute}' for h, minute in re.findall(r'(\d{1,2}):(\d{2})', m[0]))
            if hours == value.get('hours') and field_rules.BREAK_CUE.search(field_rules.hours_prefix(quote, m.start())):
                return 'break_hours'
    if obs['field'] == 'hours' and re.search(r'maintenance|점검|정기\s*청소', obs['quote'] or '', re.I):
        return 'maintenance_window'
    if obs['field'] == 'hours' and field_rules.TRANSPORT_CUE.search(obs['quote'] or '') and \
            not any(r['field'] == 'hours' for r in field_rules.extract(obs['quote'] or '')):
        return 'transport_hours'
    if venue is not None and dict(obs).get('source_type') == 'own_site' and (
            registrable_domain(url) in portal_domains or not ownership(url, venue, profile=profile)):
        return 'off_topic_page'
    if obs['field'] in _EVIDENCE_FIELDS:
        norm_quote = lambda t: re.sub(r'[\s|]+', '', t or '')
        tables = '\n'.join(' '.join(cells) for table in doc['structured']['tables'] for cells in table)
        quote = norm_quote(obs['quote'])
        if not quote or quote not in norm_quote(doc['text'] + '\n' + tables):
            return 'quote_not_in_main_text'
    if obs['field'] in ('bath_composition', 'hours', 'closures', 'foreigner_policy',
                        'tattoo_policy', 'rapid_cold_plunge', 'cold_bath_temp_c', 'sauna_temp_c'):
        expected_field = obs['field']
        value = json.loads(obs['value_json']) if obs['value_json'] else None
        if expected_field == 'hours' and isinstance(value, dict) and value.get('hours') == 'open_every_day':
            expected_field = 'closures'
        current = [row for row in field_rules.extract(obs['quote'] or '') if row['field'] == expected_field]
        if not current:
            return 'rule_no_longer_matches'
        # Scalar policies: an observation stored by an older rule version must still give the same value.
        if expected_field in ('tattoo_policy', 'foreigner_policy') and not any(row['value'] == value for row in current):
            return 'value_no_longer_matches'
    return None

def active_validation(item, doc, url, content_type, venue, *, owned_attachment=False, profile=None):
    """Validate against the in-memory document and keep hashes and the verdict."""
    obs = {**item, 'value_json': json.dumps(item['value'], ensure_ascii=False)}
    doc = {**doc, 'title': doc.get('title', ''), 'text': doc.get('text', ''),
           'structured': {**doc.get('structured', {}),
                          'tables': doc.get('structured', {}).get('tables', [])}}
    section = _roundup_section(doc, url, item['quote'])
    from ..util.documents import classify
    from ..util.source_policy import POLICY_VERSION
    verdict = classify(doc, url)
    reason = verdict['reason'] or page_verdict(obs, doc, url, content_type, venue,
                                             owned_attachment=owned_attachment, profile=profile)
    matched = bool(venue and not reason and verdict['document_kind'] not in ('event', 'listing'))
    return {**verdict, 'version': ACTIVE_VALIDATION_VERSION, 'policy_version': POLICY_VERSION,
            'attribution_status': 'single_branch' if matched else 'unconfirmed',
            'attribution_basis': ('attachment_owner' if owned_attachment else 'page_identity') if matched else 'none',
            'branch_key_hash': deterministic_id('branch', dict(venue).get('venue_key')) if matched else None,
            'reason': reason,
            'section': deterministic_id('active-section', section) if section is not None else None,
            'evidence_hash': deterministic_id(item['quote'])}
