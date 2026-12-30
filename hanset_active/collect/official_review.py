"""Offline review of exact first-party URLs. This module never grants trust."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import timedelta
from functools import cache
import re
import unicodedata
from urllib.parse import urlsplit

from hanset_active.config import load_profile
from hanset_active.util.urls import is_excluded, registrable_domain
from hanset_active.venues import is_article_title, normalize_name

from . import CollectError
from .changes import FIELDS as CHANGE_FIELDS, HEX, eligible, normalized_claim, safe_text
from .shared_hosts import DIRECTORY_IDENTITIES, SHARED, excluded_host
from .ground import ground, secrets
from .normalize import normalize_value
from .plan import identity
from .promotion import timestamp
from .promotion_policy import domain_host, inferred_domain, source_identity
from .safety import asset_type, evidence_rejection, venue_identity_safe
from .targets import source_authorization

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


REPORTABLE_SKIP_CODES = frozenset({
    'listing_venue_key', 'third_party_domain', 'unverified_root', 'prefer_claim_page',
})
_REJECTION_ORDER = ('unsafe', 'listing_venue_key', 'third_party_domain', 'unverified_binding',
                    'unverified_root', 'prefer_claim_page')
_PROPOSAL_REASONS = {
    'official_manual': '수동 등록 도메인과 업장 식별자가 일치합니다.',
    'official_website': '등록된 업장 웹사이트와 도메인이 일치합니다.',
    'direct_claim_page': '등록된 업장 페이지에 최근 직접 근거가 있습니다.',
    'official_homepage': '업장명 또는 브랜드와 홈페이지 도메인이 일치합니다.',
    'official_property': '등록된 지점 경로와 일치합니다.',
    'official_booking': '등록된 업장 웹사이트의 예약 경로입니다.',
    'public_facility': '공공기관 시설 경로와 최근 직접 근거가 일치합니다.',
    'listing_venue_key': '업장 키나 이름이 목록 서비스 또는 판매·예약 상품명에 해당합니다.',
    'third_party_domain': '외부 사이트 또는 기사·블로그·목록 경로로 제외했습니다.',
    'unverified_root': '업장 소유를 확인할 수 없는 루트 주소입니다.',
    'prefer_claim_page': '직접 근거가 있는 상세 페이지를 우선했습니다.',
}


@dataclass(frozen=True)
class ProposalDecision:
    source: str
    code: str
    direct: bool = False

    @property
    def eligible(self):
        return self.code in _PROPOSAL_REASONS and self.code not in REPORTABLE_SKIP_CODES

    @property
    def reportable(self):
        return self.code in _PROPOSAL_REASONS

    @property
    def priority(self):
        return len(_REJECTION_ORDER) if self.eligible else _REJECTION_ORDER.index(self.code)

    @property
    def reason(self):
        return _PROPOSAL_REASONS[self.code]


_TRANSACTION = re.compile(
    r'ticket(?:s|ing)?|reserve|reservations?|meetingrooms?(?:booking|rental|package)|'
    r'pensionpackages?|입장권|이용권|티켓|예매|예약|회의실대관|펜션패키지')
_ROOT_GENERIC = _GENERIC | frozenset('''
    pension resort motel hostel gym official online center centre club group company
    ticket tickets package packages 스파 사우나 호텔 펜션 리조트 찜질방 목욕탕 수영장 온천
    공식 홈페이지 예약 센터 본점 지점 korea 한국 대한민국
'''.split())


def _fold(text):
    return unicodedata.normalize('NFKC', text or '').casefold()


def listing_identity(venue, display_names):
    # is_article_title includes is_listing_title for readable names.
    for name in (venue['venue_key'].partition(':')[0], venue['name'], venue.get('name_ko'), *display_names):
        normalized = normalize_name(_fold(name))
        if normalized in DIRECTORY_IDENTITIES or is_article_title(name) or _TRANSACTION.search(normalized):
            return True
    return False


def _tokens(text):
    return {normalize_name(word) for word in re.findall(r'[a-z0-9]+|[가-힣]+', _fold(text))}


def _distinctive_root(venue, domain):
    label = domain.partition('.')[0]
    if label.startswith('xn--'):
        try:
            label = label.encode('ascii').decode('idna')
        except UnicodeError:
            return False
    label = normalize_name(_fold(label))
    excluded = _ROOT_GENERIC | _tokens(venue.get('city')) | {
        normalize_name(_fold(term)) for pair in _regions() for term in pair}

    def distinctive(token):
        if len(re.findall('[a-z]', token)) < 4 and len(re.findall('[가-힣]', token)) < 2:
            return False
        # Word breaks disappear in labels like seoulspa. Try every segmentation.
        ends = {0}
        for i in range(len(token)):
            if i in ends:
                ends.update(i + len(word) for word in excluded if token.startswith(word, i))
        return len(token) not in ends

    if not distinctive(label):
        return False
    for name in (venue['name'], venue.get('name_ko')):
        tokens = _tokens(name)
        if label in tokens or (label == normalize_name(_fold(name)) and any(map(distinctive, tokens))):
            return True
    return False


def _public(domain):
    return domain.endswith(('.go.kr', '.gov', '.or.kr'))


def _safe_url(url, source):
    # Do not turn escaped separators or dot segments into property matches.
    raw, parts = urlsplit(url), urlsplit(source)
    return (not raw.fragment and raw.port in (None, 443) and '\\' not in url
            and not re.search(r'%(?:2f|5c|2e|3f|23|25)', raw.path, re.I)
            and not parts.query and domain_host(parts.hostname.rstrip('.'))
            and not asset_type(None, source)
            and not parts.path.lower().endswith(('.json', '.css', '.js', '.woff', '.woff2', '.xml'))
            and all(re.fullmatch(r'[\w.-]+', p) and p not in ('.', '..') for p in _path(source)))


def _canonical(url):
    try:
        result = source_identity(url, 'web')
        host = urlsplit(result).hostname
        if (not _safe_url(url, result) or excluded_host(host)
                or any(p.lower() not in _GENERIC and SHARED.search(p.lower()) for p in _path(result))):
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


_EDITORIAL_PATH = re.compile(
    r'/(?:blogs?|posts?|articles?|stories|reviews?|directories|directory|listings?|'
    r'travel[-_]guides?|tourspots?|attractions?)(?:/|$)'
    r'|/(?:19|20)\d{2}/(?:0?[1-9]|1[0-2])(?:/|$)'
    r'|/best[-_][^/]+[-_](?:in|of|for)[-_]'
    r'|/(?:top[-_]?\d+|how[-_]to|things[-_]to[-_]do)[-_]'
    r'|[-_](?:reviews?|travel[-_]guide)(?:\.html?)?(?:/|$)', re.I)


def _third_party_url(url):
    """Proposal veto only. Ownership still requires a complete canonical binding."""
    parts = urlsplit(url)
    return excluded_host(parts.hostname) or bool(_EDITORIAL_PATH.search(parts.path))


def _registered_url(venue):
    website = venue.get('website') or ''
    return 'https://' + website[7:] if website.lower().startswith('http://') else website


def _safe_name(name, credentials):
    return (isinstance(name, str) and 0 < len(name) <= 200 and name.isprintable()
            and not re.search(r'@|https?://|(?:^|\s)(?:tel|fax)\b', name, re.I)
            and sum(c.isdigit() for c in name) < 7 and safe_text(name)
            and not evidence_rejection(name, credentials))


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
    """Require a current, located web observation for the authorized page."""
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


_HOLD_PRIORITY = ('claim_missing', 'evidence_mismatch', 'branch_mismatch', 'redirect',
                  'evidence_expired', 'model_confirmation_required', 'binding_revoked',
                  'direct_evidence_unavailable')


def supporting_evidence(claims_by_id, event, now):
    """(claim, None) when the event's exact URL/branch/field/qualifier/value is
    still backed today by direct evidence, else (None, fixed_hold_reason).

    claims_by_id: {claim_id: claim} from a single store.read_claims(db) call.
    A redirect observation can never satisfy direct_evidence (requested==final).
    """
    claim_ids = event.get('claim_ids') or []
    claims = [claims_by_id.get(cid) for cid in claim_ids]
    if not claim_ids or any(claim is None for claim in claims):
        return None, 'claim_missing'
    if event.get('requested_url') != event.get('final_url'):
        return None, 'redirect'
    failures = []
    for claim in claims:
        item = normalized_claim(claim)
        if item is None or item.get('reason'):
            continue
        if (item['field'] != event['field']
                or item['qualifier_key'] != event['qualifier_key']
                or item['value_json'] != event['new_value_json']
                or item['comparison_key'] != event['new_comparison_key']):
            failures.append('evidence_mismatch')
            continue
        if (claim.get('requested_url') != event['requested_url']
                or claim.get('final_url') != event['final_url']):
            failures.append('branch_mismatch')
            continue
        if direct_evidence(claim, now):
            return claim, None
        observed = timestamp(claim.get('seen_at'))
        if not observed or now - observed > timedelta(days=90):
            failures.append('evidence_expired')
        elif not claim.get('model_confirmed'):
            failures.append('model_confirmation_required')
        elif claim.get('binding_current') == 0 or claim.get('policy_revoked'):
            failures.append('binding_revoked')
        else:
            failures.append('direct_evidence_unavailable')
    return None, (min(failures, key=_HOLD_PRIORITY.index) if failures else 'claim_missing')


class OfficialReview:
    """Match inventory records conservatively. No model, network or writes."""

    def __init__(self, inventory, *, claims=(), now=None, proposal=False):
        self.directories = inventory.get('directory_domains', frozenset())
        self.complete = inventory.get('db_status', 'ok') == 'ok'
        self.venues = {identity(v): v for v in inventory['recorded_venues']}
        self.targets = {identity(t): t for t in inventory['authorization']}
        self.owners = defaultdict(set)
        self.domains = defaultdict(set)
        self.websites = {}
        self.direct = set()
        self.credentials = secrets()
        for key, venue in self.venues.items():
            site = _canonical(_registered_url(venue))
            if site:
                self.websites[key] = site
                self.domains[registrable_domain(site)].add(key)
        candidates = defaultdict(list)
        for target in inventory['authorization']:
            for url in target['official_urls']:
                try:
                    source = source_identity(url, 'web', review_only=proposal)
                except (CollectError, ValueError, TypeError):
                    continue
                candidates[identity(target), source].append(target)
                self.owners[source].add(identity(target))
                self.domains[registrable_domain(source)].add(identity(target))
        for claim in claims:
            key, source = identity(claim), claim.get('requested_url')
            if (key in self.venues and (key, source) in candidates and now
                    and (proposal or _public(registrable_domain(source)))
                    and direct_evidence(claim, now)
                    and any(source_authorization(t, source) == claim['source_authorization']
                            for t in candidates[key, source])):
                self.direct.add((key, source))

    def _third_party_registration(self, key):
        site = self.websites.get(key)
        if site:
            # _canonical already checked the host, but not the proposal path rules.
            return bool(_EDITORIAL_PATH.search(urlsplit(site).path))
        # Shared hosts and some listing paths already failed _canonical. Only
        # classify them for reporting if the original registration is safe.
        website = _registered_url(self.venues[key])
        try:
            source = source_identity(website, 'web', review_only=True)
            return _safe_url(website, source) and _third_party_url(source)
        except (CollectError, ValueError, AttributeError, TypeError):
            return False

    def proposal(self, target, url):
        """Classify only registered, authorized URLs. Silent decisions veto duplicates."""
        key = identity(target)
        venue = self.venues.get(key)
        try:
            source = source_identity(url, 'web', review_only=True)
        except (CollectError, ValueError, TypeError):
            return None
        silent = ProposalDecision(source, 'unsafe')
        if (not venue or venue['state'] == 'closed' or target.get('manual_identity_ambiguous')
                or not target.get('enabled', True) or url not in target['official_urls']
                or self.owners[source] != {key} or not venue_identity_safe(*key, self.credentials)
                or not safe_text(source) or registrable_domain(source) not in target['domains']):
            return silent
        # Derived additions use the registered name. Validate all manual aliases
        # before reporting a canonical URL, regardless of the input order.
        inputs = target.get('review_inputs')
        aliases = inputs.get(source, [(venue['name'], url)]) if inputs is not None else [(target['name'], url)]
        display_names = set()
        for name, raw in aliases:
            if (not _safe_url(raw, source) or not raw.isprintable() or raw != raw.strip()
                    or urlsplit(raw).netloc.endswith(':') or is_excluded(raw)):
                return silent
            display_names.add(name)
        names = [venue['name'], *display_names, key[1]]
        if venue.get('name_ko'):
            names.append(venue['name_ko'])
        if not re.fullmatch('[0-9a-f]{64}', key[0]):
            names.append(key[0])
        if (not all(_safe_name(name, self.credentials) for name in names)
                or is_excluded(*names, source)):
            return silent
        direct = (key, source) in self.direct
        if listing_identity(venue, display_names):
            return ProposalDecision(source, 'listing_venue_key', direct)
        # A recorded article cannot establish ownership of a derived root or sibling.
        if _third_party_url(source) or self._third_party_registration(key):
            return ProposalDecision(source, 'third_party_domain', direct)
        # Require the full production source check even after safety classification.
        binding = self._binding(target, url)
        if not binding:
            return ProposalDecision(source, 'unverified_binding', direct)
        if binding == 'public':
            code = 'public_facility'
        elif not _path(source):
            owned = _distinctive_root(venue, registrable_domain(source))
            code = 'official_homepage' if owned else 'unverified_root'
        elif direct:
            code = 'direct_claim_page'
        else:
            code = 'official_' + binding
        return ProposalDecision(source, code, direct)

    def reason(self, target, url):
        return _REASONS.get(self._binding(target, url))

    def _binding(self, target, url):
        key = identity(target)
        venue = self.venues.get(key)
        name = (venue or target).get('name')
        source = _canonical(url)
        if (not self.complete or not source or registrable_domain(source) in self.directories
                or self.owners[source] != {key} or target.get('manual_identity_ambiguous')
                or not venue_identity_safe(*key, self.credentials)
                or not _safe_name(name, self.credentials) or is_article_title(name)
                or is_excluded(name, key[1], target['name'])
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
            return 'manual'
        if not site or registrable_domain(site) != domain:
            return None
        if shared or _public(domain):
            if not _property_path(site, source, venue) or any(
                    other != key and self.websites.get(other) == site for other in self.domains[domain]):
                return None
            if _public(domain):
                return 'public' if (key, source) in self.direct else None
        if _BOOKING.intersection(urlsplit(source).hostname.split('.') + list(_path(source))):
            return 'booking'
        return 'property' if shared else 'website'

    def matches(self, approval):
        """Validate an already loaded approval against today's exact authorization."""
        key = identity(approval)
        target = self.targets.get(key)
        return bool(target and key in self.venues and approval['source_kind'] == 'web'
                    and not approval.get('review_only') and approval['domain_boundary_reviewed'] is True
                    and approval['approved_at']
                    and approval['registrable_domain'] == registrable_domain(approval['source_url'])
                    and self.reason(target, approval['source_url']))


def _refreshed_disposition(receipt, now):
    """A later successful re-extraction overrides the original disposition.

    Receipts may be sqlite3.Row (evidence_gaps) or dict (_latest); index both.
    """
    if receipt['refresh_result'] == 'applied':
        at = timestamp(receipt['refresh_checked_at'])
        if at is not None and at <= now:
            return 'applied'
    return receipt['disposition']


def evidence_gaps(db, inventory, claims, policy, now, *, states=None):
    """Return exact authorized keys only. A policy never supplies a fetch job."""
    review = OfficialReview(inventory, claims=claims, now=now)
    audit, approved = audit_approvals(policy['approvals'], review)
    current, unconfirmed, stale = set(), defaultdict(set), set()
    for claim in claims:
        url = claim['requested_url']
        if url not in approved or url != claim['final_url'] or not claim['source_authorization']:
            continue
        key = (url, *identity(claim))
        if direct_evidence(claim, now):
            current.add(key)
        elif claim['binding_current'] and (at := timestamp(claim['seen_at'])) and at <= now:
            if now - at > timedelta(days=90):
                stale.add(key)
            elif not claim['model_confirmed']:
                unconfirmed[key].add(claim['content_hash'])
    gaps, due = set(), set()
    counts = Counter(approved=audit['approvals'], blocked=audit['blocked'])
    receipts = {}
    if approved and db and db.execute("SELECT 1 FROM sqlite_master WHERE name='web_receipt_scopes'").fetchone():
        refreshed = db.execute("SELECT 1 FROM sqlite_master WHERE name='evidence_refresh'").fetchone()
        query = ('SELECT r.*,f.checked_at AS refresh_checked_at,f.result AS refresh_result '
                 'FROM receipts r LEFT JOIN evidence_refresh f USING(receipt_id)'
                 if refreshed else 'SELECT r.*,NULL AS refresh_checked_at,NULL AS refresh_result FROM receipts r')
        for row in db.execute(query + " WHERE r.source_kind='web' ORDER BY r.created_at"):
            if row['requested_url'] in approved:
                receipts[row['requested_url'], row['venue_id'], row['venue_key']] = row
    for approval in policy['approvals']:
        url = approval['source_url']
        if url not in approved:
            continue
        key = url, *identity(approval)
        if key in current:
            counts['current'] += 1
            if states is not None:
                states[key] = 'current'
            continue
        gaps.add(key)
        receipt = receipts.get(key)
        if receipt and receipt['content_hash'] in unconfirmed[key]:
            state = 'unconfirmed'
        elif receipt is None:
            state = 'missing'
            due.add(key)
        else:
            disposition = _refreshed_disposition(receipt, now)
            state = 'stale' if key in stale else 'without_direct_evidence'
            if disposition in ('empty_extraction', 'applied', 'rules_only'):
                counts[disposition] += 1
            at = timestamp(receipt['refresh_checked_at'] or receipt['created_at'])
            if (key in stale and not receipt['refresh_checked_at']) or (at and now - at >= timedelta(days=1)):
                due.add(key)
        counts[state] += 1
        if states is not None:
            states[key] = state
    counts.update(gaps=len(gaps), due=len(due))
    return gaps, due, counts


def policy_approval_reasons(approvals):
    """Policy-only blockers derived from the approval list itself, never from inventory.

    Returns (reasons, blocked, duplicate_urls, approvals_count) where reasons[i]
    is the first policy-only blocker for approval i, or None when a review must
    decide (target_removed / ownership_or_binding_unverified / current).
    """
    urls = Counter(row['source_url'] for row in approvals)
    origins = defaultdict(set)
    for row in approvals:
        origins[identity(row), row['registrable_domain']].add(row['document_origin_group'])
    blocked = Counter()
    reasons = []
    for row in approvals:
        url = row['source_url']
        if urls[url] > 1:
            reason = 'duplicate_source_url'
        elif len(origins[identity(row), row['registrable_domain']]) > 1:
            reason = 'ambiguous_document_origin'
        elif row['source_kind'] != 'web' or row.get('review_only'):
            reason = 'not_official_web'
        else:
            reason = None
        if reason:
            blocked[reason] += 1
        reasons.append(reason)
    return reasons, blocked, sum(n > 1 for n in urls.values()), len(approvals)


def audit_approvals(approvals, review, *, reasons=None):
    reasons_list, blocked, duplicate_urls, _ = policy_approval_reasons(approvals)
    current = set()
    for row, reason in zip(approvals, reasons_list):
        url = row['source_url']
        if reason is None:
            if identity(row) not in review.targets:
                reason = 'target_removed'
            elif not review.matches(row):
                reason = 'ownership_or_binding_unverified'
            else:
                current.add(url)
            if reason:
                # Only the review-dependent blockers are added here; the
                # policy-only blockers were already counted by policy_approval_reasons.
                blocked[reason] += 1
        if reasons is not None:
            reasons.append(reason)
    return {'approvals': len(approvals), 'current_official_urls': len(current),
            'blocked': sum(blocked.values()), 'blocked_reasons': blocked,
            'duplicate_urls': duplicate_urls}, current


def public_evidence(settings, targets):
    """Only public facilities require a matching field observation at draft time."""
    if not any(_public(registrable_domain(url)) for t in targets for url in t['official_urls']):
        return []
    return _read_evidence(settings, strict=False)


def _read_evidence(settings, *, strict):
    """Read committed observations without creating a collector or its sidecars."""
    from .diagnostic_db import ledger
    from .store import read_claims
    path = settings.data_dir / 'collector.sqlite3'
    if path.is_symlink():
        raise CollectError('state_corrupt')
    with ledger(path) as db:
        if strict and db is None and any(path.with_name(path.name + suffix).exists()
                                         for suffix in ('-wal', '-shm', '-journal')):
            raise CollectError('state_corrupt')
        if strict and db is not None and not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='claims'").fetchone():
            raise CollectError('state_corrupt')
        if db is not None:
            db.audit_dir = settings.active_dir
        return read_claims(db)


def proposal_evidence(settings):
    return _read_evidence(settings, strict=True)
