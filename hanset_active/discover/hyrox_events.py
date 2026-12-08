"""URL and structured location checks for HYROX find-my-race discovery."""
from collections import defaultdict
import json
import re
import unicodedata
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from ..util.urls import registrable_domain

LISTING_URL = 'https://hyrox.com/find-my-race/'
_HOST = 'hyrox.com'
_EVENT_TYPES = {'Event', 'SportsEvent'}
_SLUG_CITIES = {'incheon', 'seoul', 'busan', 'daegu', 'daejeon', 'gwangju', 'ulsan', 'suwon', 'goyang', 'korea'}
_COUNTRIES = {'kr', 'kor', 'korea', 'republic of korea', 'korea, republic of', 'south korea', '대한민국', '한국'}
_LOCALITIES = (_SLUG_CITIES - {'korea'}) | {
    '서울', '서울특별시', '인천', '부산', '대구', '대전', '광주', '울산', '수원', '수원시', '고양', '고양시',
    '인천광역시', '부산광역시', '대구광역시', '대전광역시', '광주광역시', '울산광역시',
}
_LOCATION_FIELDS = ('location', 'address', 'addressCountry')
_PLACE_FIELDS = (*_LOCATION_FIELDS, 'name', 'addressLocality', 'addressRegion')
_MICRODATA = ', '.join(f'[itemprop~="{field}"]' for field in _PLACE_FIELDS)


def event_slug(url):
    """Normalize a historical race URL for replay checks."""
    if not url:
        return ''
    parts = urlsplit(url)
    if not parts.hostname or registrable_domain(url) != _HOST:
        return ''
    match = re.fullmatch(r'/(?:[a-z]{2}(?:-[a-z]{2})?/)?event/([^/]+)/?', parts.path, re.I)
    slug = unquote(match[1]).casefold() if match else ''
    return slug if '/' not in slug else ''


def on_host(url):
    return urlsplit(url).hostname == _HOST


def korean_slug(url):
    return on_host(url) and bool(_SLUG_CITIES.intersection(re.findall(r'[^\W_]+', event_slug(url))))


def _values(value):
    return value if isinstance(value, list) else [value]


def _types(node):
    return {re.sub(r'^(?:https?://schema\.org/|schema:)', '', kind)
            for kind in _values(node.get('@type')) if isinstance(kind, str)}


def _link(base, value):
    try:
        return urljoin(base, value) if isinstance(value, str) and value else ''
    except ValueError:
        return ''


def _structured_nodes(soup):
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            stack = [json.loads(script.string or script.get_text())]
        except (ValueError, RecursionError):
            yield None
            continue
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(reversed(node))
            elif isinstance(node, dict):
                yield node
                stack.extend(reversed(node.values()))


def _references(nodes, base):
    references = defaultdict(list)
    for node in nodes:
        if node.keys() - {'@id', '@type', '@context'} and (key := _link(base, node.get('@id'))):
            references[key].append(node)
    return references


def _declared_slug(value, base):
    """The HYROX event slug a url/@id value declares, or '' for non-event URLs."""
    if isinstance(value, dict):
        value = value.get('@id')
    return event_slug(_link(base, value))


def _about_nodes(value, base, references):
    """Yield the event nodes a WebPage.about names or references.

    ``about`` may be an inline node, an ``@id`` string, or a ``{"@id": ...}``
    stub. The reference forms must resolve through ``references`` exactly as
    ``_location_values`` does; yielding the stub object instead would add the
    wrong ``id()`` to the foreign set, because that stub is not the event node
    returned from ``@graph``.
    """
    for item in _values(value):
        ref = _link(base, item.get('@id') if isinstance(item, dict) else item)
        if ref and ref in references:
            yield from references[ref]
        elif isinstance(item, dict):
            yield item


def _foreign_events(nodes, url, references):
    """IDs of event nodes positively attributed to a page other than this detail URL."""
    detail = event_slug(url)
    foreign = set()
    for node in nodes:
        if _types(node) & _EVENT_TYPES and any(
                (slug := _declared_slug(value, url)) and slug != detail
                for value in (node.get('url'), node.get('@id'))):
            foreign.add(id(node))
    for node in nodes:
        if 'WebPage' not in _types(node):
            continue
        # Only a WebPage that identifies itself as a *different HYROX event page*
        # is treated as claiming the events it names. A sitewide or opaque
        # WebPage URL must not disqualify a legitimate on-page event; event_slug()
        # deliberately returns '' for non-event URLs.
        page = _declared_slug(node.get('url') or node.get('@id'), url)
        if page and page != detail:
            foreign.update(id(event) for event in _about_nodes(node.get('about'), url, references))
    return foreign


def _detail_id(value, base, validate):
    # Fragment IDs identify nodes in a document. They may have a separate URL.
    if not isinstance(value, str) or '#' in value:
        return ''
    url = validate(_link(base, value))
    return url if event_slug(url) else ''


def _listing_target(entry, members, base, validate):
    targets = set()
    for node in (entry, *members):
        if 'url' in node:
            value = node['url']
            if isinstance(value, dict):
                value = value.get('@id')
            url = validate(_link(base, value))
            if not event_slug(url):
                return ''
            targets.add(url)
        if target := _detail_id(node.get('@id'), base, validate):
            targets.add(target)
    return targets.pop() if len(targets) == 1 else ''


def listing_urls(content, base, validate):
    """Yield unambiguous detail targets from the original listing JSON-LD."""
    soup = BeautifulSoup(content, 'lxml', from_encoding='utf-8')
    nodes = [node for node in _structured_nodes(soup) if node is not None]
    references = _references(nodes, base)
    listed = set()
    for entry in nodes:
        if 'ListItem' not in _types(entry):
            continue
        items = _values(entry['item']) if 'item' in entry else []
        members = []
        for item in items:
            if isinstance(item, dict):
                members.append(item)
                ref = item.get('@id')
            else:
                ref = item
                members.append({'@id': ref})
            members.extend(references.get(_link(base, ref), ()))
        listed.update(map(id, members))
        if len(items) <= 1 and (target := _listing_target(entry, members, base, validate)):
            yield target
    for node in nodes:
        if id(node) not in listed and _types(node) & _EVENT_TYPES:
            if target := _listing_target(node, (), base, validate):
                yield target


def _location_values(value, field, base, references, seen=frozenset()):
    """Yield each declared geographic value, with empty values marking ambiguity."""
    if isinstance(value, list) and value:
        for item in value:
            yield from _location_values(item, field, base, references, seen)
        return
    ref = _link(base, value.get('@id') if isinstance(value, dict) else value)
    if ref in references and ref not in seen:
        for node in references[ref]:
            yield from _location_values(node, field, base, references, seen | {ref})
    elif isinstance(value, dict):
        fields = ('name', 'identifier', '@value') if field == 'addressCountry' else (*_PLACE_FIELDS, '@value')
        declared = [key for key in fields if key in value]
        if not declared:
            yield field, ''
        for key in declared:
            nested_field = field if field == 'addressCountry' or key == '@value' else key
            yield from _location_values(value[key], nested_field, base, references, seen)
    else:
        yield field, value if isinstance(value, str) else ''


def _microdata_text(node):
    text = []
    for string in node.find_all(string=True):
        for parent in string.parents:
            if parent is node:
                text.append(str(string))
                break
            if parent.has_attr('itemprop') or parent.name in ('nav', 'script', 'style'):
                break
    return ' '.join(text).strip()


def _microdata_values(soup):
    for node in soup.select(_MICRODATA):
        fields = set(node['itemprop'].split())
        parent = node.find_parent(attrs={'itemprop': re.compile(r'\b(?:location|address|addressCountry)\b')})
        attributes = ('content', 'value') if node.name == 'data' else ('content',)
        declared = [node[attr] for attr in attributes if node.has_attr(attr)]
        for field in _PLACE_FIELDS if parent else _LOCATION_FIELDS:
            if field not in fields:
                continue
            kind = 'addressCountry' if parent and 'addressCountry' in parent['itemprop'].split() else field
            for value in declared:
                yield kind, value
            if text := _microdata_text(node):
                yield kind, text
            elif not declared and not node.select_one(_MICRODATA):
                yield kind, ''


def _korean_value(field, value):
    normalized = ' '.join(unicodedata.normalize('NFKC', value).casefold().split())
    if field == 'addressCountry':
        return normalized in _COUNTRIES
    if field in ('addressLocality', 'addressRegion'):
        return normalized in _LOCALITIES
    # A free-form structured value may contain several geographic terms.
    return normalized in _COUNTRIES or all(
        part.strip() in _LOCALITIES | _COUNTRIES for part in normalized.split(','))


def detail_identity(content, url):
    """Return the event identity only when all structured geography is Korean."""
    from .candidates import clean_text
    from .web_seeds import generic_title

    soup = BeautifulSoup(content, 'lxml', from_encoding='utf-8')
    nodes = list(_structured_nodes(soup))
    if None in nodes:
        return None
    references = _references(nodes, url)
    events = [node for node in nodes if _types(node) & _EVENT_TYPES]
    event_ids = {_link(url, event.get('@id')) for event in events} - {''}
    geography = []
    try:
        for node in nodes:
            if not (_types(node) & _EVENT_TYPES or _link(url, node.get('@id')) in event_ids):
                continue
            for field in _LOCATION_FIELDS:
                if field in node:
                    geography.extend(_location_values(node[field], field, url, references))
    except RecursionError:
        return None
    geography.extend(_microdata_values(soup))
    if any(not _korean_value(field, value) for field, value in geography):
        return None
    foreign = _foreign_events(nodes, url, references)
    names = {name for event in events if id(event) not in foreign
             if (name := clean_text(event.get('name')))}
    name = next(iter(names)) if len(names) == 1 else ''
    if not name and (heading := soup.select_one('h1') or soup.title):
        name = clean_text(heading.get_text(' ', strip=True))
        if generic_title(name):
            name = ''
    if name:
        address = clean_text(', '.join(dict.fromkeys(value for _, value in geography)))
        return name, address
