"""Bounded, local operator approvals; no DNS, fetches or inferred official trust."""
import hashlib
import ipaddress
import json
import os
import re
import stat
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from hanset_active.crawl_policy import is_korean_news, is_naver
from hanset_active.util.urls import MULTI_LABEL_SUFFIXES, is_collect_denied, is_excluded, literal_private, registrable_domain

from . import CollectError
from .config import official_site, canonical_instagram, handle_valid, outside
from .normalize import stable_json
from .targets import canonical_requested_url

MAX_POLICY_BYTES = 512_000
MAX_APPROVALS = 1000
_KEYS = {'venue_id', 'venue_key', 'source_url', 'source_kind', 'registrable_domain',
         'domain_boundary_reviewed', 'document_origin_group', 'approved_at', 'official_handle', 'review_only'}
_COMMON_SUFFIXES = {'com', 'org', 'net', 'edu', 'gov'}
_TEST_SUFFIXES = {'example', 'test', 'invalid'}
_HOST_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')


class PolicyInvalid(CollectError):
    """Keep the original public error code and a bounded audit detail."""

    def __init__(self, detail):
        super().__init__('promotion_policy_invalid')
        self.detail = detail


def _policy_object(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise PolicyInvalid('duplicate_json_key')
    return row


def source_identity(url, kind, *, review_only=False, historical=False):
    if not isinstance(url, str) or len(url) > 2000:
        raise ValueError
    if kind == 'instagram':
        if review_only:
            raise ValueError
        return canonical_instagram(url)[0]
    if kind != 'web':
        raise ValueError
    canonical = canonical_requested_url(url, max_length=2000, historical=historical)
    if literal_private(canonical) or (not historical and is_collect_denied(canonical)):
        raise ValueError
    if not review_only and any(is_naver(item) or is_korean_news(item) or is_excluded(item)
                               for item in (url, canonical)):
        raise ValueError
    return canonical


def domain_host(host):
    return 0 < len(host) <= 253 and all(_HOST_LABEL.fullmatch(label) for label in host.split('.'))


def inferred_domain(url, *, testing=False):
    host = urlsplit(url).hostname.rstrip('.')
    if not domain_host(host):
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    labels = host.split('.')
    if len(labels) >= 2 and '.'.join(labels[-2:]) in MULTI_LABEL_SUFFIXES:
        return registrable_domain(url) if len(labels) >= 3 else None
    suffixes = _COMMON_SUFFIXES | _TEST_SUFFIXES if testing else _COMMON_SUFFIXES
    if len(labels) >= 2 and labels[-1] in suffixes:
        return registrable_domain(url)
    return None


def _reviewed_domain(url, domain):
    host = urlsplit(url).hostname.rstrip('.')
    if not isinstance(domain, str) or '.' not in domain or not domain_host(domain) or not domain_host(host):
        return False
    if not (host == domain or host.endswith('.' + domain)):
        return False
    # The helper is authoritative only for its small known suffix set and
    # common single-label suffixes. Other boundaries require the explicit
    # operator attestation already required by the policy schema.
    if domain in MULTI_LABEL_SUFFIXES:
        return False
    if ('.'.join(host.split('.')[-2:]) in MULTI_LABEL_SUFFIXES
            or host.rsplit('.', 1)[-1] in _COMMON_SUFFIXES | _TEST_SUFFIXES):
        return domain == inferred_domain(url, testing=True)
    return True


def load_policy(path=None, *, today=None):
    """Missing policy grants nothing. A supplied malformed file fails closed."""
    if path is None:
        return {'approvals': [], 'fingerprint': None}
    detail = 'policy_file'
    try:
        raw_path = Path(path)
        outside(raw_path)
        fd = os.open(raw_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_POLICY_BYTES:
                raise ValueError
            blob = stream.read(MAX_POLICY_BYTES + 1)
        if len(blob) > MAX_POLICY_BYTES:
            raise ValueError
        detail = 'policy_schema'
        data = json.loads(blob, object_pairs_hook=_policy_object)
        if not isinstance(data, dict) or set(data) != {'schema_version', 'approvals'} or type(data['schema_version']) is not int or data['schema_version'] != 1:
            raise ValueError
        rows = data['approvals']
        if not isinstance(rows, list) or len(rows) > MAX_APPROVALS:
            raise ValueError
        approvals = []
        retired = 0
        for row in rows:
            detail = 'approval_schema'
            required = _KEYS - {'official_handle', 'review_only'}
            if not isinstance(row, dict) or set(row) - _KEYS or not required <= set(row):
                raise ValueError
            if not all(isinstance(row[key], str) and row[key].strip() and len(row[key]) <= 200
                       for key in ('venue_id', 'venue_key', 'document_origin_group')):
                raise ValueError
            detail = 'approval_date'
            approved = date.fromisoformat(row['approved_at'])
            if approved.isoformat() != row['approved_at'] or (today and approved > today):
                raise ValueError
            detail = 'source_identity'
            review_only = row.get('review_only', False)
            if type(review_only) is not bool or ('review_only' in row and row['source_kind'] != 'web'):
                raise ValueError
            url = source_identity(row['source_url'], row['source_kind'], review_only=review_only, historical=True)
            detail = 'domain_boundary'
            if row['domain_boundary_reviewed'] is not True or not _reviewed_domain(url, row['registrable_domain']):
                raise ValueError
            detail = 'source_handle'
            if row['source_kind'] == 'instagram':
                if not handle_valid(row.get('official_handle')):
                    raise ValueError
                canonical_instagram(url, handle=row['official_handle'])
            elif 'official_handle' in row:
                raise ValueError
            if row['source_kind'] == 'web' and (is_collect_denied(url) or not review_only and not official_site(url)):
                retired += 1
                continue
            approvals.append({**row, 'source_url': url})
        if retired and not approvals:
            raise ValueError
        approvals.sort(key=stable_json)
        return {'approvals': approvals, 'retired': retired, 'fingerprint': hashlib.sha256(stable_json(approvals).encode()).hexdigest()}
    except PolicyInvalid:
        raise
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, RuntimeError, CollectError):
        raise PolicyInvalid(detail) from None


def resolve_policy(settings, *, today):
    """Resolve once. Only the selection label may leave the diagnostic."""
    override = os.environ.get('HANSET_COLLECT_PROMOTION_POLICY')
    if override:
        return 'override', load_policy(override, today=today)
    path = settings.data_dir / 'promotion_policy.json'
    try:
        path.lstat()
    except FileNotFoundError:
        return 'absent', None
    except OSError:
        raise CollectError('promotion_policy_invalid') from None
    return 'default', load_policy(path, today=today)


def configured_policy(settings, *, today):
    """Return None for a missing default and distinguish it from an empty policy."""
    return resolve_policy(settings, today=today)[1]


def approval_for(claim, policy):
    try:
        kind = claim['source_kind']
        url = source_identity(claim['source_url'], kind, review_only=kind == 'web')
    except (ValueError, TypeError, CollectError):
        return None, 'invalid_source_url'
    matches = [row for row in policy['approvals'] if row['source_url'] == url]
    if len(matches) > 1:
        return None, 'ambiguous_source_approval'
    if not matches:
        return None, 'source_not_approved'
    row = matches[0]
    if any(row[key] != claim[key] for key in ('venue_id', 'venue_key', 'source_kind')):
        return None, 'venue_approval_mismatch'
    return row, None
