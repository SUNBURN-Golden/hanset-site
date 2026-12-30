"""Deterministic URL identity without DNS resolution or network access."""
import json
import re
from functools import lru_cache
import ipaddress
import socket
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode, unquote, unquote_to_bytes
from .pii import strip_pii

from .source_policy import (NAVER_DOMAINS, official_denial, COLLECT_DENIED, INSTAGRAM_DOMAINS, collection_denial, decoded_path,
                            document_path_veto as deny_category, normalized_host,
                            MULTI_LABEL_SUFFIXES, registrable_domain)

DENIED = INSTAGRAM_DOMAINS
DECLINED_LISTING_TERMS = ('runport', '런포트')

def canonicalize(url: str, base: str | None = None, *, preserve_path: bool = False) -> str:
    """Normalize identity by default; opt in to retaining a fetch path verbatim."""
    from urllib.parse import urljoin
    if not isinstance(url, str) or any(ord(c) < 32 or ord(c) == 127 for c in url):
        raise ValueError('Invalid URL')
    p = urlsplit(urljoin(base, url) if base else url)
    if p.scheme.lower() not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise ValueError('Only anonymous HTTP URLs are supported')
    host = normalized_host(p.geturl())
    if not host:
        raise ValueError('Invalid authority')
    port = p.port
    authority = ('[' + host + ']' if ':' in host else host)
    if port and (p.scheme.lower(), port) not in (('http',80),('https',443)):
        authority += ':' + str(port)
    query = [(k,v) for k,v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith('utm_') and k.lower() not in ('fbclid','gclid')]
    path = p.path if preserve_path else p.path.rstrip('/')
    normalized = urlunsplit((p.scheme.lower(), authority, path, urlencode(sorted(query)), ''))
    if preserve_path:
        # strip_pii decodes escapes. Validate without using that decoded form
        # as the request path, and never repair a sensitive fetch URL.
        decoded = unquote(normalized)
        if strip_pii(decoded) != decoded:
            raise ValueError('Unsafe fetch URL')
        return normalized
    return strip_pii(normalized)

def same_fetch_target(a: str, b: str) -> bool:
    """Compare HTTP targets after decoding escapes within each path segment."""
    def target(url):
        parts = urlsplit(url)
        port = parts.port if parts.port is not None else {'http': 80, 'https': 443}.get(parts.scheme)
        # Split before decoding to distinguish an escaped slash from a separator.
        segments = tuple(unquote_to_bytes(part) for part in (parts.path or '/').split('/'))
        return (parts.scheme, parts.hostname, port,
                segments, parse_qsl(parts.query, keep_blank_values=True))

    return target(a) == target(b)

def is_denied(url: str, denied_domains=DENIED) -> bool:
    host = (urlsplit(url).hostname or '').lower().rstrip('.')
    return any(host == d or host.endswith('.' + d) for d in denied_domains)

def is_collect_denied(url: str) -> bool:
    return bool(collection_denial(url))

def is_excluded(*values: str, terms=()) -> bool:
    if not terms:
        from ..config import load_profile
        terms = (*load_profile()['exclusion_terms'], *DECLINED_LISTING_TERMS)
    return any(t.casefold() in v.casefold() for t in terms for v in values if v)

SHARED_WEB_DOMAINS = frozenset({
    'airbnb.com', 'blogger.com', 'blogspot.com', 'daum.net', 'expedia.com', 'expedia.co.kr',
    'foursquare.com', 'g.page', 'goo.gl',
    'google.co.kr', 'google.com', 'hotels.com', 'kakao.com', 'kayak.com', 'openstreetmap.org',
    'trip.com', 'trivago.com', 'veltra.com', 'yelp.com',
}) | NAVER_DOMAINS

_SHARED_HOST = re.compile(r'(?:^|\.)(?:blog|blogs|directory|directories|listings?|ota|maps?|reviews?|news)(?:\.|$)', re.I)

@lru_cache(maxsize=1)
def _source_profile():
    from ..config import load_profile
    return load_profile()


def official_site(url, *, profile=None, directories=()):
    from ..crawl_policy import is_korean_news
    from . import followups
    profile = _source_profile() if profile is None else profile
    host = normalized_host(url)
    if (not host or "://" not in url or official_denial(url, directories=directories)
            or is_korean_news(url) or _SHARED_HOST.search(host) or is_denied(url, profile['denied_domains'])
            or is_excluded(url, terms=profile['exclusion_terms'])):
        return False
    shared = followups.portal_domains(profile) | SHARED_WEB_DOMAINS | set(profile['reservation_platform_domains'])
    shared |= set(profile['sns_domains'])
    return (registrable_domain(host) not in shared
            and not any(host.startswith(pattern.removesuffix('*'))
                        for pattern in profile['aggregator_domains'] if pattern.endswith('*')))


def literal_private(url: str) -> bool:
    host = (urlsplit(url).hostname or '').lower().rstrip('.')
    if host == 'localhost' or host.endswith(('.localhost','.local','.internal')) or ('.' not in host and ':' not in host):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # libc also interprets short, octal and hexadecimal IPv4 spellings.
        try:
            ip = ipaddress.IPv4Address(socket.inet_aton(host))
        except (OSError, ValueError):
            return False
    if ip.version == 4 and ip in ipaddress.ip_network('198.18.0.0/15'):
        return False
    return not ip.is_global


def task_targets(kind, url, payload):
    if url:
        yield url
    if payload:
        if isinstance(payload, str):
            payload = json.loads(payload or '{}')
        if isinstance(payload, dict):
            for field in ('url', 'parent_url', 'target_url', 'source_url', 'website'):
                if payload.get(field):
                    yield payload[field]


def admitted_url(url):
    return not (is_collect_denied(url) or is_excluded(url, unquote(url)))


def task_denial(db, task):
    """Check legacy tasks including source-only and parent-only search jobs."""
    from ..source_revocations import denied
    from .source_policy import search_denied
    seen = set()
    while task:
        row = dict(task)
        payload = row.get('payload') or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (ValueError, RecursionError):
                return 'invalid_payload'
        if not isinstance(payload, dict):
            return 'invalid_payload'
        for value in (*task_targets(row.get('kind'), row.get('url'), payload), row.get('parent_url'),
                      row.get('domain'), payload.get('domain'), payload.get('target_domain')):
            if value and denied(db, value):
                return collection_denial(value) or 'source_revoked'
        if payload.get('target') == 'instagram_handle' or search_denied(payload.get('query', '')):
            return 'denied_search'
        if row.get('source_id'):
            source = db.execute('SELECT domain,url FROM sources WHERE source_id=?', (row['source_id'],)).fetchone()
            if source and denied(db, *source):
                return 'denied_source'
        parent = row.get('parent_task_id') or payload.get('parent_task_id')
        if parent and not isinstance(parent, str):
            return 'invalid_payload'
        if not parent:
            break
        if parent in seen:
            return 'cyclic_lineage'
        seen.add(parent)
        task = db.execute('SELECT * FROM tasks WHERE task_id=?', (parent,)).fetchone()
    return None
