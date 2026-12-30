"""Explicit local approval registry; prose in legacy sources is never executable policy."""
import json
import os
import math
import datetime as dt
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit, quote, unquote

from hanset_active.crawl_policy import is_korean_news
from hanset_active.util.urls import official_site
from hanset_active.util.source_policy import POLICY_VERSION, normalized_host, collection_denial

REPO = Path(__file__).resolve().parents[1]


class Rejected(ValueError):
    """Safe reason code only: never include page data or credentials in errors."""


def _repository_marker(directory):
    marker = directory / '.git'
    if marker.is_symlink():
        return True
    if not marker.exists():
        return False
    # Some sandboxes mount an empty read-only directory at the temporary
    # root's .git path. It cannot hold a checkout. Keep rejecting real
    # repositories, worktree pointers, symlinks and ordinary empty markers.
    try:
        if (directory == Path('/tmp') and marker.is_dir() and marker.is_mount()
                and os.statvfs(marker).f_flag & os.ST_RDONLY and not any(marker.iterdir())):
            return False
    except OSError:
        pass
    return True


def external_path(path):
    path = Path(path).expanduser().resolve()
    if path == REPO or REPO in path.parents or any(_repository_marker(p) for p in path.parents):
        raise Rejected('state_inside_repository')
    return path


def state_path():
    return external_path(Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state')) / 'hanset-collector')


def load(path=None):
    cfg = _registry(path)
    for seed in cfg['seeds']:
        seed_policy(cfg, seed, check_freshness=False)
    return cfg


def _registry(path):
    cfg = json.loads(Path(__file__).with_name('config.json').read_text())
    exclusions = {key: list(cfg[key]) for key in ('excluded_terms', 'excluded_venues')}
    if path:
        cfg.update(json.loads(external_path(path).read_text()))
    for key, mandatory in exclusions.items():
        if not isinstance(cfg[key], list) or not all(isinstance(x, str) and x for x in cfg[key]):
            raise Rejected('invalid_exclusions')
        cfg[key] = list(dict.fromkeys(mandatory + cfg[key]))
    for key in ('daily_candidates', 'daily_new_bodies', 'daily_attempts', 'max_depth',
                'lease_seconds', 'max_requests', 'max_response_bytes', 'max_total_bytes',
                'request_timeout', 'max_redirects'):
        if type(cfg[key]) is not int or cfg[key] <= 0:
            raise Rejected('invalid_config')
    if (cfg['max_depth'] > 2 or type(cfg['domain_concurrency']) is not int or cfg['domain_concurrency'] != 1
            or any(type(cfg[key]) not in (int, float) or not math.isfinite(cfg[key]) or cfg[key] < 0
                   for key in ('min_interval', 'global_gap'))):
        raise Rejected('unsafe_config')
    for p in cfg['policies']:
        u = urlsplit(p['origin'])
        if (u.scheme != 'https' or not normalized_host(p['origin']) or u.port not in (None, 443)
                or u.path or u.query or u.fragment):
            raise Rejected('invalid_policy_origin')
        if type(p.get('requires_directory_snapshot', False)) is not bool:
            raise Rejected('invalid_policy')
        if not p.get('public') or not p.get('paths') or (
                is_korean_news(p['origin']) and not p.get('robots_reviewed_at')):
            raise Rejected('incomplete_policy')
        if 'robots_reviewed_at' in p:
            try:
                dt.date.fromisoformat(p['robots_reviewed_at'])
            except (ValueError, TypeError):
                raise Rejected('invalid_robots_review_date') from None
        if any(not x.startswith('/') for x in p['paths']):
            raise Rejected('invalid_policy_path')
        delay = p.get('crawl_delay', 0)
        if not isinstance(delay, (int, float)) or not math.isfinite(delay) or delay < 0:
            raise Rejected('invalid_crawl_delay')
        interval = p.get('recheck_seconds', 86400)
        if type(interval) is not int or interval < 300:
            raise Rejected('invalid_recheck_interval')
    if any(not isinstance(x, str) or not x.startswith('chrome-extension://') or
           '/' in x[len('chrome-extension://'):] for x in cfg['extension_origins']):
        raise Rejected('invalid_extension_origin')
    return cfg


def inventory_urls(path):
    """Validate historical input without returning a runnable configuration."""
    from .privacy_filter import safe_url
    cfg = _registry(path)
    urls = [p['origin'] for p in cfg['policies']]
    for seed in cfg['seeds']:
        if not normalized_host(seed):
            raise Rejected('invalid_seed')
        policy, route = _registered_path(cfg, urlsplit(safe_url(seed)))
        if not policy or is_korean_news(seed) and _disallowed(policy, route):
            raise Rejected('access_not_approved')
        urls.append(seed)
    return urls


def policy_path(value):
    return quote(unicodedata.normalize('NFKC', unquote(unquote(value))), safe="/:@!$&'()*+,;=-._~")


def _origin_key(url):
    host = (url.hostname or '').lower().rstrip('.').encode('idna').decode('ascii')
    return url.scheme, host, url.port or 443


def _review_is_fresh(policy, now):
    try:
        reviewed = dt.date.fromisoformat(policy.get('robots_reviewed_at'))
    except (TypeError, ValueError):
        return False
    # Operators date robots reviews in KST.
    today = dt.datetime.fromtimestamp(time.time() if now is None else now,
                                      dt.timezone(dt.timedelta(hours=9))).date()
    return 0 <= (today - reviewed).days <= 90


def collection_url(value, *, rendering=False):
    from .privacy_filter import safe_url

    url = safe_url(value)
    if collection_denial(value, rendering=rendering) or collection_denial(url, rendering=rendering):
        raise Rejected('access_not_approved')
    return url


def browser_policy_for_origin(cfg, origin, now=None):
    """Check eligibility to register browser consent for a canonical HTTPS origin."""
    key = _origin_key(urlsplit(collection_url(origin)))
    reason = 'access_not_approved'
    for p in cfg['policies']:
        if _origin_key(urlsplit(p['origin'])) == key and p.get('public') and p.get('browser'):
            if p.get('paths') and (not is_korean_news(origin) or _review_is_fresh(p, now)):
                return p
            reason = 'robots_review_stale'
    raise Rejected(reason)


def _matching_policy(cfg, url, rendering=False):
    return _registered_path(cfg, urlsplit(collection_url(url, rendering=rendering)))


def _registered_path(cfg, u):
    key = _origin_key(u)
    for p in cfg['policies']:
        paths = [policy_path(x) for x in p['paths']]
        if _origin_key(urlsplit(p['origin'])) == key and any(
                u.path == x or u.path.startswith(x if x.endswith('/') else x + '/') for x in paths):
            return p, u.path
    return None, u.path


def _disallowed(policy, path):
    return any(path.startswith(policy_path(x)) for x in policy.get('disallow', []))


def seed_policy(cfg, url, *, now=None, check_freshness=True):
    """Check an explicit seed; config loading validates coverage independently of age."""
    policy, path = _matching_policy(cfg, url)
    news = is_korean_news(url)
    if not policy or not policy.get('public') or (news and _disallowed(policy, path)):
        raise Rejected('access_not_approved')
    if news and check_freshness and not _review_is_fresh(policy, now):
        raise Rejected('robots_review_stale')
    return policy


def official_allowed(cfg, policy, url):
    # Operators can import a versioned domain-only snapshot without DB access.
    snapshot = cfg.get('directory_exclusions')
    if snapshot is None:
        return not policy.get('requires_directory_snapshot') and official_site(url)
    if (not isinstance(snapshot, dict) or snapshot.get('policy_version') != POLICY_VERSION
            or not isinstance(snapshot.get('domains'), list)
            or any(not normalized_host(d) or d != normalized_host(d) for d in snapshot['domains'])):
        return False
    return official_site(url, directories=snapshot['domains'])


def policy_for(cfg, url, browser=False, now=None, required=True, *, rendering=False):
    policy, path = _matching_policy(cfg, url, rendering=rendering)
    reason = 'access_not_approved'
    if policy and policy.get('public') and (not browser or policy.get('browser')):
        news = is_korean_news(url)
        if news and not _review_is_fresh(policy, now):
            reason = 'robots_review_stale'
        elif not news or not _disallowed(policy, path):
            if policy.get('official_venues') and not official_allowed(cfg, policy, url):
                return {**policy, 'official_venues': []}
            return policy
    if required:
        raise Rejected(reason)
    return {}  # Manual DOM clips may be clues; this never grants network access.
