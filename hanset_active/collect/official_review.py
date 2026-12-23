"""Offline review of exact first-party URLs. This module never grants trust."""
from collections import defaultdict
from datetime import timedelta
from functools import cache
import re
from urllib.parse import urlsplit

from hanset_active.config import load_profile
from hanset_active.util.urls import is_excluded, registrable_domain
from hanset_active.venues import is_article_title, normalize_name

from . import CollectError
from .changes import FIELDS as CHANGE_FIELDS, HEX, eligible, normalized_claim, safe_text
from .config import official_site
from .ground import ground, secrets
from .normalize import normalize_value
from .plan import identity
from .promotion import timestamp
from .promotion_policy import domain_host, inferred_domain, source_identity
from .safety import asset_type, evidence_rejection, venue_identity_safe
from .targets import source_authorization

# Additional shared platforms seen in discovery. Match labels, including
# country-specific variants, before considering any recorded ownership.
_SHARED = re.compile(
    r'(?:^|[.-])(?:airbnb|agoda|expedia|hotels\w*|travelmyth|tripadvisor|'
    r'kayak|trip|trivago|klook|yanolja|goodchoice|myrealtrip|traveloka|'
    r'visitseoul|visitkorea|tourism|touristinfo|tourportal|'
    r'obud|saunaasia|findmy\w*|hyresult\w*|hyrox\w*|roxskin|daangn|coupang|'
    r'gmarket|carrot|tavily|wikipedia|wikimedia|namu|reddit|threads|twitter|'
    r'x|tiktok|linkedin|facebook|youtube|instagram|naver|pstatic|daum|kakao|'
    r'google|googleapis|googleusercontent|gstatic|amazonaws|cloudfront|'
    r'cloudflare|jsdelivr|github|githubusercontent|wordpress|blogspot|'
    r'blog\w*|news\w*|apis?\d*|cdn\d*|static|assets?|fonts?|maps?|search|'
    r'listings?|directories|directory|reviews?|portal|marketplace|aggregator|ota)(?:[.-]|$)')
_CHAIN = re.compile(
    r'(?:shillahotels|shillastay|lottehotel|marriott|accor|hyatt|hilton|ihg|'
    r'wyndhamhotels|fourseasons|okura|sonohotelsresorts|chain)(?:[.-]|$)')
_GENERIC = frozenset('''
    ko kr en eng kor home homepage main index index.html index.do hotels hotel
    facilities facility wellness fitness sauna spa pool bath information info
    access hours price prices pricing fee fees services service guide details
    about closure closures booking book reservations reservation reserve
'''.split())
_BOOKING = {'booking', 'book', 'reservations', 'reservation', 'reserve'}
_REASONS = {
    'website': '등록된 업장 웹사이트와 도메인이 일치합니다. 소유권과 직접 근거를 검토하세요.',
    'manual': '수동 등록 도메인과 업장 식별자가 일치합니다. 업장 웹사이트 등록과 소유권 검토가 필요합니다.',
    'property': '등록된 지점 경로와 일치합니다. 해당 지점의 직접 근거를 검토하세요.',
    'booking': '등록된 사이트의 예약 경로입니다. 동일 운영자의 예약 페이지인지 검토하세요.',
    'public': '공공기관의 시설 경로와 해당 필드의 근거가 있습니다. 시설과 출처를 검토하세요.',
}


def _public(domain):
    return domain.endswith(('.go.kr', '.gov', '.or.kr'))


def excluded_host(host):
    """One-way veto only. A passing host is never proof of ownership."""
    host = host.lower().rstrip('.')
    return (not domain_host(host) or bool(_SHARED.search(host))
            or registrable_domain(host).startswith('booking.')
            or not official_site('https://' + host))


def _canonical(url):
    try:
        # Do not turn escaped separators or dot segments into property matches.
        parsed = urlsplit(url)
        if (parsed.fragment or parsed.port not in (None, 443) or '\\' in url
                or re.search(r'%(?:2f|5c|2e|3f|23|25)', parsed.path, re.I)):
            return None
        result = source_identity(url, 'web')
        parts = urlsplit(result)
        host = parts.hostname
        if (parts.query or excluded_host(host) or asset_type(None, result)
                or parts.path.lower().endswith(('.json', '.css', '.js', '.woff', '.woff2', '.xml'))
                or not all(re.fullmatch(r'[\w.-]+', p) and p not in ('.', '..')
                           and (p.lower() in _GENERIC or not _SHARED.search(p.lower()))
                           for p in parts.path.split('/')[1:])):
            return None
        # Unknown suffix boundaries require manual review outside the draft.
        if not inferred_domain(result, testing=True) and not (
                host.endswith('.kr') and host.removeprefix('www.').count('.') == 1):
            return None
        return result
    except (CollectError, ValueError, AttributeError, TypeError):
        return None


def _path(url):
    return tuple(urlsplit(url).path.split('/')[1:])


def _venue_name(name, credentials):
    return (isinstance(name, str) and 0 < len(name) <= 200 and name.isprintable()
            and not re.search(r'@|https?://|(?:^|\s)(?:tel|fax)\b', name, re.I)
            and sum(c.isdigit() for c in name) < 7 and safe_text(name)
            and not evidence_rejection(name, credentials) and not is_article_title(name))


@cache
def _regions():
    return tuple((row['ko'], row['id']) for row in load_profile()['regions'])


def _property_path(website, url, venue):
    """The complete recorded property path must survive. No substring matches."""
    registered, current = _path(website), _path(url)
    location = ' '.join(venue.get(k) or '' for k in ('name', 'name_ko', 'city')).lower()
    def regions(text):
        words = set(re.findall(r'[a-z]+', text.lower()))
        return {en for ko, en in _regions() if ko in text or en in words}

    places, route = regions(location), regions('/'.join(registered))
    if places and (route - places or (not route and not _public(registrable_domain(website)))):
        return False
    return (any(segment.lower() not in _GENERIC for segment in registered)
            and current[:len(registered)] == registered
            and all(segment.lower() in _GENERIC for segment in current[len(registered):]))


def direct_evidence(claim, now):
    """Require a current, located web observation for the public-agency exception."""
    if (not eligible(claim) or not claim.get('source_authorization')
            or claim.get('binding_current') != 1 or not claim.get('model_confirmed')
            or claim.get('extraction_method') not in ('rules', 'model')
            or claim.get('requested_url') != claim.get('final_url')):
        return False
    observed = timestamp(claim.get('seen_at'))
    if not observed or not timedelta() <= now - observed <= timedelta(days=90):
        return False
    offsets = (claim.get('locator') or {}).get('char_offsets')
    if (not isinstance(offsets, list) or len(offsets) != 2
            or not all(type(value) is int for value in offsets) or not 0 <= offsets[0] < offsets[1]):
        return False
    normalized = (normalized_claim(claim) if claim['field'] in CHANGE_FIELDS
                  else normalize_value(claim['field'], claim['value']))
    if not normalized or normalized['reason']:
        return False
    if claim.get('quote'):
        kept, _ = ground(claim['quote'], [claim], web=True)
        return bool(kept and kept[0]['value'] == claim['value'])
    # The facts-only collector keeps the original span digest, never the text.
    proof = claim['locator'].get('grounding', {})
    return proof.get('version') == 1 and bool(HEX.fullmatch(proof.get('span_hash', '')))


class OfficialReview:
    """Match inventory records conservatively. No model, network or writes."""

    def __init__(self, inventory, *, claims=(), now=None):
        self.venues = {identity(v): v for v in inventory['recorded_venues']}
        self.targets = {identity(t): t for t in inventory['authorization']}
        self.owners = defaultdict(set)
        self.domains = defaultdict(set)
        self.websites = {}
        self.direct = set()
        self.credentials = secrets()
        for key, venue in self.venues.items():
            website = venue.get('website') or ''
            if website.lower().startswith('http://'):
                website = 'https://' + website[7:]
            site = _canonical(website)
            if site:
                self.websites[key] = site
                self.domains[registrable_domain(site)].add(key)
        for target in inventory['authorization']:
            for url in target['official_urls']:
                try:
                    source = source_identity(url, 'web')
                except (CollectError, ValueError, TypeError):
                    continue
                self.owners[source].add(identity(target))
                self.domains[registrable_domain(source)].add(identity(target))
        for claim in claims:
            target = self.targets.get(identity(claim))
            source = claim.get('requested_url')
            if (target and source in self.owners and _public(registrable_domain(source))
                    and now and direct_evidence(claim, now)
                    and source_authorization(target, source) == claim['source_authorization']):
                self.direct.add((identity(target), source))

    def reason(self, target, url):
        key = identity(target)
        venue = self.venues.get(key)
        name = (venue or target).get('name')
        source = _canonical(url)
        if (not source or self.owners[source] != {key} or target.get('manual_identity_ambiguous')
                or not venue_identity_safe(*key, self.credentials)
                or not _venue_name(name, self.credentials) or is_excluded(name, key[1], target['name'])
                or (venue and venue['state'] == 'closed')
                or not source_authorization(target, source)):
            return None
        domain = registrable_domain(source)
        site = self.websites.get(key)
        shared = len(self.domains[domain]) > 1 or _CHAIN.search(domain)
        if not venue:
            # An explicit manual record is reviewable, never a trusted ownership
            # proof. Discovery/seed URLs and automatically inferred domains fail.
            label = domain.split('.')[0]
            if (shared or _public(domain) or target.get('declared_domains') != {domain}
                    or target['domains'] != {domain} or label != normalize_name(key[1])
                    or label not in re.findall(r'[\w-]+', name.casefold())
                    or url in target.get('seed_urls', ())):
                return None
            return _REASONS['manual']
        if not site or registrable_domain(site) != domain:
            return None
        if shared or _public(domain):
            if not _property_path(site, source, venue) or any(
                    other != key and self.websites.get(other) == site for other in self.domains[domain]):
                return None
            if _public(domain):
                return _REASONS['public'] if (key, source) in self.direct else None
        if _BOOKING.intersection(urlsplit(source).hostname.split('.') + list(_path(source))):
            return _REASONS['booking']
        return _REASONS['property' if shared else 'website']

    def matches(self, approval):
        """Validate an already loaded approval against today's exact authorization."""
        key = identity(approval)
        target = self.targets.get(key)
        return bool(target and key in self.venues and approval['source_kind'] == 'web'
                    and not approval.get('review_only') and approval['domain_boundary_reviewed'] is True
                    and approval['approved_at']
                    and approval['registrable_domain'] == registrable_domain(approval['source_url'])
                    and self.reason(target, approval['source_url']))


def public_evidence(settings, targets):
    """Only public facilities require a matching field observation at draft time."""
    if not any(_public(registrable_domain(url)) for t in targets for url in t['official_urls']):
        return []
    from .diagnostic_db import ledger
    from .store import read_claims
    path = settings.data_dir / 'collector.sqlite3'
    if path.is_symlink():
        raise CollectError('state_corrupt')
    with ledger(path) as db:
        return read_claims(db)
