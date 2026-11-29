"""Bounded URL discovery. Parsing never authorizes fetching discovered destinations."""
import json
import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import urljoin
from .config import Rejected, policy_for
from .privacy_filter import safe_url
from .schema import digest


JSON_ADAPTERS = ('crossref', 'pubmed', 'search')


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            value = dict(attrs).get('href')
            if value and len(self.links) < 500:
                self.links.append(value)


def _row_urls(rows, field):
    if not isinstance(rows, list):
        raise Rejected('invalid_api')
    urls = []
    for row in rows:
        url = row.get(field) if isinstance(row, dict) else None
        if not isinstance(url, str) or not url.strip():
            raise Rejected('invalid_api')
        urls.append(url)
    return urls


def _pubmed_urls(data):
    ids = None
    for envelope, field in (('result', 'uids'), ('esearchresult', 'idlist')):
        if envelope not in data:
            continue
        result = data[envelope]
        values = result.get(field) if isinstance(result, dict) else None
        if not isinstance(values, list) or any(type(value) not in (str, int) for value in values):
            raise Rejected('invalid_api')
        if ids is None:
            ids = values
    if ids is None:
        raise Rejected('invalid_api')
    return ['https://pubmed.ncbi.nlm.nih.gov/' + str(value) + '/' for value in ids if str(value).isdigit()]


def _reject_json_constant(_constant):
    raise ValueError


def discover(kind, raw, base):
    if len(raw) > 2000000:
        raise Rejected('discovery_too_large')
    urls = []
    if kind in ('rss', 'atom', 'sitemap'):
        if '<!DOCTYPE' in raw.upper() or '<!ENTITY' in raw.upper():
            raise Rejected('unsafe_xml')
        try: root = ET.fromstring(raw)
        except ET.ParseError: raise Rejected('invalid_feed') from None
        for e in root.iter():
            tag = e.tag.rsplit('}', 1)[-1]
            if tag == 'loc' or tag == 'link':
                if e.attrib.get('rel', 'alternate') in ('alternate', 'canonical'):
                    urls.append(e.attrib.get('href') or e.text or '')
    elif kind == 'links':
        parser = Links()
        parser.feed(raw)
        urls = parser.links
    elif kind in JSON_ADAPTERS:
        try:
            data = json.loads(raw, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError):
            raise Rejected('invalid_api') from None
        if not isinstance(data, dict):
            raise Rejected('invalid_api')
        if kind == 'crossref':
            message = data.get('message')
            if not isinstance(message, dict):
                raise Rejected('invalid_api')
            urls = _row_urls(message.get('items'), 'URL')
        elif kind == 'pubmed':
            urls = _pubmed_urls(data)
        else:
            urls = _row_urls(data.get('results'), 'url')
    else:
        raise Rejected('unknown_adapter')
    out = []
    for u in urls[:500]:
        try:
            u = safe_url(urljoin(base, u))
        except ValueError:
            continue
        if u not in out:
            out.append(u)
    return out


def ingest(worker, kind, raw, base, depth=0, cursor=None):
    """Called only with memory-resident response from the gated fetcher."""
    if depth > worker.cfg['max_depth']:
        raise Rejected('depth_limit')
    previous = worker.store.db.execute('SELECT data FROM checkpoints WHERE seed=?', (safe_url(base),)).fetchone()
    checkpoint = json.loads(previous[0]) if previous else {'cursors': [], 'urls': []}
    cursor_key = digest(cursor) if cursor else None
    if cursor_key and cursor_key in checkpoint['cursors']:
        raise Rejected('repeated_cursor')
    urls = discover(kind, raw, base)
    policy = policy_for(worker.cfg, base, now=worker.clock(), required=True)
    patterns = [re.compile(pattern) for pattern in policy.get('url_include', [])]
    if patterns:
        urls = [u for u in urls if any(r.search(u) for r in patterns)]
    complete = True
    for url in urls:
        if url not in checkpoint['urls']:
            if len(checkpoint['urls']) >= 500:
                complete = False
                break
            try:
                worker.candidate(url, depth=depth)
            except Rejected as exc:
                if str(exc) in ('quota_exhausted', 'defer_until_next_day'):
                    complete = False
                    break  # Keep progress and accept the page already collected.
                continue  # One excluded/unsafe destination cannot revoke its parent.
            checkpoint['urls'].append(url)
    if cursor_key and complete:
        checkpoint['cursors'].append(cursor_key)
    if len(checkpoint['cursors']) > 20 or len(checkpoint['urls']) > 500:
        raise Rejected('pagination_limit')
    worker.store.db.execute('INSERT OR REPLACE INTO checkpoints VALUES (?,?)', (safe_url(base), json.dumps(checkpoint)))
    return urls
