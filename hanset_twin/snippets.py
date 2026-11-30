"""Read operator-curated evidence from local JSONL."""
from dataclasses import dataclass
from datetime import date
import json
import re

from hanset_active.collect.safety import contains_personal_data
from hanset_active.config import REPO_ROOT
from hanset_active.crawl_policy import is_korean_news, is_naver
from hanset_active.db import deterministic_id
from hanset_active.discover.candidates import public_url
from hanset_active.util.urls import canonicalize, is_denied

DEFAULT_SNIPPETS = REPO_ROOT / 'data' / 'verified' / 'official_snippets.jsonl'


@dataclass(frozen=True)
class Snippet:
    source_url: str | None
    checked_at: str | None
    page_sha256: str | None
    quote: str
    line: int
    rejection: str | None

    @property
    def fetched_at(self):
        return self.checked_at + 'T00:00:00+09:00' if self.checked_at else None


@dataclass(frozen=True)
class SnippetItem:
    branch: str
    canonical_url: str
    source_url: str | None
    fetched_at: str | None
    content_hash: str
    snippets: tuple[Snippet, ...]


def _checked_date(value):
    if isinstance(value, str):
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
    return None


def _source(url):
    try:
        if is_denied(url) or is_naver(url) or is_korean_news(url):
            return None, 'denied_source'
    except ValueError:
        return None, 'no_source_url'
    safe_url = public_url(url)
    return (safe_url, None) if safe_url else (None, 'no_source_url')


def _parse_line(raw, line):
    try:
        raw.encode('utf-8')
        row = json.loads(raw)
        if isinstance(row, dict):
            branch, url, quote = (row[key] if isinstance(row.get(key), str) else ''
                                  for key in ('branch', 'source_url', 'quote'))
            for value in (branch, url, quote):
                value.encode('utf-8')
        else:
            row = None
    except (ValueError, RecursionError):
        row = None
    if row is None:
        return '', None, Snippet(None, None, None, '', line, 'invalid_snippet')

    checked_at = _checked_date(row.get('checked_at'))
    page_hash = row.get('page_sha256')
    page_hash = (page_hash.lower() if isinstance(page_hash, str)
                 and re.fullmatch(r'[0-9a-fA-F]{64}', page_hash) else None)
    source_url, rejection = _source(url)
    if contains_personal_data(quote):
        rejection = 'pii_rejected'
    elif rejection is None:
        if 'negative' in row:
            rejection = 'unsupported_negative'
        elif len(quote) > 240:
            rejection = 'quote_too_long'
        elif not quote.strip():
            rejection = 'no_quote'
        elif not checked_at:
            rejection = 'invalid_checked_at'
        elif not page_hash:
            rejection = 'invalid_page_sha256'
    canonical = canonicalize(source_url) if source_url else None
    return branch, canonical, Snippet(source_url, checked_at, page_hash, quote, line, rejection)


def load(path):
    groups = {}
    try:
        stream = path.open(encoding='utf-8-sig', errors='surrogateescape')
    except FileNotFoundError:
        return {}
    with stream:
        for line, raw in enumerate(stream, 1):
            if not raw.strip():
                continue
            branch, canonical, snippet = _parse_line(raw, line)
            # An invalid URL or unreadable row cannot be assigned to a page.
            groups.setdefault((branch, canonical, None if canonical else line), []).append(snippet)

    items = {}
    for (branch, canonical, ungrouped_line), snippets in groups.items():
        quotes_and_hashes = sorted((s.quote, s.page_sha256 or '') for s in snippets)
        quotes = [quote for quote, _ in quotes_and_hashes]
        if canonical:
            item_id = 'official_snippet:' + deterministic_id(branch, canonical, quotes)
        else:
            item_id = 'official_snippet:' + deterministic_id('invalid_line', ungrouped_line, branch, quotes)
        url = min((s.source_url for s in snippets if s.source_url), default=None)
        fetched_at = max((s.fetched_at for s in snippets if s.checked_at), default=None)
        items[item_id] = SnippetItem(branch, canonical or item_id, url, fetched_at,
                                     deterministic_id(quotes_and_hashes), tuple(snippets))
    return items
