"""Transient primary-entity checks. Return codes only, never structured data."""
import re
from urllib.parse import urljoin

from .source_policy import FOREIGN_CITY, collection_denial

_VENUES = {'LocalBusiness', 'HealthClub', 'SportsActivityLocation', 'Hotel', 'DaySpa',
           'ExerciseGym', 'SportsClub', 'HealthAndBeautyBusiness', 'Place', 'FitnessCenter'}
_DOMESTIC = {'kr', 'kor', 'korea', 'korea, republic of', 'republic of korea', 'south korea', '대한민국', '한국'}


def _many(value):
    return value if isinstance(value, list) else [value]


def _types(node):
    return {str(kind).rsplit('/', 1)[-1].removeprefix('schema:') for kind in _many(node.get('@type'))}


def classify(doc, url):
    """Resolve representative nodes before looking at their location or type."""
    structured = doc.get('structured', {})
    nodes = []
    pending = list(_many(structured.get('jsonld', [])))
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            nodes.append(item)
            pending.extend(_many(item.get('@graph', [])))
    def absolute(value):
        try:
            return urljoin(url, value)
        except ValueError:
            return value

    refs = {absolute(n['@id']): n for n in nodes if isinstance(n.get('@id'), str) and len(n) > 1}

    def resolve(value):
        key = value.get('@id') if isinstance(value, dict) else value
        return refs.get(absolute(key), value) if isinstance(key, str) else value

    from .source_policy import decoded_path, normalized_host
    if normalized_host(url) == 'hyrox.com' and decoded_path(url).rstrip('/') == '/find-my-race':
        return dict(document_kind='listing', country_status='unknown', reason=None)
    primary, about = [], []
    for node in nodes:
        kinds = _types(node)
        if 'ProfilePage' in kinds:
            primary.append(node)
        if kinds & {'WebPage', 'ProfilePage', 'Article', 'ItemPage'} or 'mainEntity' in node:
            primary.extend(resolve(n) for n in _many(node.get('mainEntity')))
            about.extend(resolve(n) for n in _many(node.get('about')))
            # A facility node that embeds a mainEntity (e.g. an Offer) must keep
            # its own type and country; otherwise the sub-entity erases the
            # explicit overseas location.
            if kinds & _VENUES or any(k in node for k in ('address', 'addressCountry', 'addressLocality', 'location', 'addressRegion')):
                primary.append(node)
    primary = [p for p in primary if isinstance(p, dict)]
    if not primary:
        primary = [p for p in about if isinstance(p, dict)]
    if not primary:
        primary = [n for n in nodes if _types(n) & _VENUES] or nodes
    primary = list({id(p): p for p in primary}.values())
    types = set().union(*map(_types, primary))
    heading = ' '.join(str(v or '') for v in (doc.get('title'), structured.get('primary')))
    if types & {'Person', 'ProfilePage', 'Athlete'} or re.search(
            r'\bathlete (?:profile|results)\b|선수\s*(?:프로필|기록)', heading, re.I):
        kind = 'person'
    elif 'SportsEvent' in types or 'Event' in types and not types & _VENUES:
        kind = 'event'
    elif 'ItemList' in types or sum(bool(_types(n) & _VENUES) for n in primary) > 1:
        kind = 'listing'
    else:
        kind = 'venue' if types & _VENUES else 'other'
    countries, seen = set(), set()
    for _ in range(5):
        nested = []
        for item in primary:
            if not isinstance(item, dict) or id(item) in seen:
                continue
            seen.add(id(item))
            if FOREIGN_CITY.search(str(item.get('name') or '')):
                countries.add('foreign')
            for country in _many(item.get('addressCountry')):
                country = resolve(country)
                if isinstance(country, dict):
                    country = country.get('name') or country.get('identifier')
                if isinstance(country, str) and country.strip():
                    countries.add('domestic' if country.strip().casefold() in _DOMESTIC else 'foreign')
            for key in ('location', 'address', 'addressLocality', 'addressRegion'):
                for value in _many(item.get(key)):
                    value = resolve(value)
                    if isinstance(value, str) and FOREIGN_CITY.search(value):
                        countries.add('foreign')
                    if isinstance(value, dict):
                        nested.append(value)
        primary = nested
    if FOREIGN_CITY.search(heading):
        countries.add('foreign')
    country = 'conflict' if len(countries) > 1 else next(iter(countries), 'unknown')
    reason = collection_denial(url)
    if kind == 'person':
        reason = 'personal_data'
    elif 'foreign' in countries:
        reason = 'foreign_document'
    elif kind == 'event' and country != 'domestic':
        from .source_policy import korean_slug
        if not korean_slug(url) and not re.search(r'서울|부산|인천|korea|seoul|busan|incheon', heading, re.I):
            reason = 'unattributed_event'
    return dict(document_kind=kind, country_status=country, reason=reason)


def html_verdict(content, url):
    from ..extract.html import extract
    return classify(extract(content, url), url)
