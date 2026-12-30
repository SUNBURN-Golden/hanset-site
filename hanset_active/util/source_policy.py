"""Offline policy primitives. A transport decision never grants ownership."""
import ipaddress
import posixpath
import re
import unicodedata
from urllib.parse import unquote, urlsplit

POLICY_VERSION = '1229a-01R-v3'
NAVER_DOMAINS = frozenset(('naver.com', 'naver.me', 'naver.net', 'pstatic.net', 'naver.co.kr'))
INSTAGRAM_DOMAINS = ('instagram.com', 'instagr.am', 'cdninstagram.com')
COLLECT_DENIED = (*INSTAGRAM_DOMAINS, *sorted(NAVER_DOMAINS), 'hycoach.ai')


def normalized_host(value):
    """Accept a DNS host or anonymous HTTP(S) URL. Invalid input returns empty."""
    if not isinstance(value, str) or not value or re.search(r'[\x00-\x1f\x7f\\]', value):
        return ''
    try:
        full = '://' in value
        parts = urlsplit(value if full else 'https://' + value)
        if (parts.scheme not in ('http', 'https') or not parts.hostname
                or not full and any((parts.path, parts.query, parts.fragment))
                or value != value.strip() or re.search(r'[@%\s]', parts.netloc) or parts.netloc.endswith(':')
                or parts.port == 0):
            return ''
        if ':' in parts.hostname:
            if not re.fullmatch(r'\[[0-9a-fA-F:.]+\](?::[0-9]+)?', parts.netloc):
                return ''
            return str(ipaddress.IPv6Address(parts.hostname))
        host = parts.hostname.encode('idna').decode().lower().removesuffix('.')
        if len(host) <= 253 and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                                    for label in host.split('.')):
            return host
    except (ValueError, UnicodeError):
        pass
    return ''


MULTI_LABEL_SUFFIXES = frozenset({'co.kr', 'or.kr', 'go.kr', 'ac.kr', 'co.uk', 'com.au', 'co.jp',
                                  'co.id', 'com.br', 'com.vn', 'co.za'})

def registrable_domain(url: str) -> str:
    host = ((urlsplit(url).hostname or '') if '://' in url else url).lower().rstrip('.')
    if not host.isascii():
        host = normalized_host(host)
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    parts = host.split('.')
    suffix = '.'.join(parts[-2:])
    return '.'.join(parts[-3:]) if suffix in MULTI_LABEL_SUFFIXES else suffix


HYROX_CITIES = {'incheon', 'seoul', 'busan', 'daegu', 'daejeon', 'gwangju', 'ulsan', 'suwon', 'goyang', 'korea'}


def event_slug(url):
    """Normalize a historical race URL for replay checks."""
    if not url:
        return ''
    parts = urlsplit(url)
    if not parts.hostname or registrable_domain(url) != 'hyrox.com':
        return ''
    match = re.fullmatch(r'/(?:[a-z]{2}(?:-[a-z]{2})?/)?event/([^/]+)/?', parts.path, re.I)
    slug = unquote(match[1]).casefold() if match else ''
    return slug if '/' not in slug else ''


def on_host(url):
    return urlsplit(url).hostname == 'hyrox.com'


def korean_slug(url):
    return on_host(url) and bool(HYROX_CITIES.intersection(re.findall(r'[^\W_]+', event_slug(url))))


def host_matches(host, domains):
    return any(host == domain or host.endswith('.' + domain) for domain in domains)


def resource_path(path):
    """Match HTTP dot segments and unreserved escapes for decisions only."""
    def escape(match):
        char = chr(int(match[0][1:], 16))
        return char if re.fullmatch(r'[a-zA-Z0-9._~-]', char) else match[0].upper()

    segments = []
    path = re.sub(r'%[a-fA-F0-9]{2}', escape, path)
    for segment in path.split('/')[1:]:
        if segment == '..':
            if segments:
                segments.pop()
        elif segment != '.':
            segments.append(segment)
    if path.endswith(('/.', '/..')):
        segments.append('')
    return '/' + '/'.join(segments)


def decoded_path(url):
    path = urlsplit(url).path
    for _ in range(4):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    path = unicodedata.normalize('NFKC', path).replace(chr(92), '/').casefold()
    # Check the resolved path too. Never rewrite the transport target here.
    if '/.' in path:
        path = posixpath.normpath(path)
    return re.sub(r'/+', '/', path)


FOREIGN_CITY = re.compile(r'(?<![a-z])(?:tokyo|osaka|kyoto|london|new[-_ ]york|paris|berlin|sydney|'
                          r'singapore|taipei|hong[-_ ]kong|shanghai|bangkok|dubai|los[-_ ]angeles|'
                          r'melbourne|jakarta|toronto|chicago|madrid|amsterdam|vancouver|san[-_ ]francisco|'
                          r'munich|hamburg|barcelona|beijing|hanoi|manila|seattle|boston|bali|'
                          r'도쿄|오사카|런던|뉴욕|싱가포르|방콕)(?![a-z])', re.I)
# A country label is enough to place a branch outside Korea, even when the city
# itself is missing from FOREIGN_CITY (e.g. "Fukuoka, Japan").
FOREIGN_COUNTRY = re.compile(r'(?<![a-z])(?:japan|japanese|china|chinese|hong kong|macau|taiwan|usa|u\.s\.a\.|'
                             r'united states|america|vietnam|thailand|germany|france|united kingdom|england|'
                             r'italy|spain|canada|australia|new zealand|india|indonesia|malaysia|philippines|'
                             r'singapore|russia|brazil|mexico|일본|중국|대만|베트남|태국|독일|프랑스|영국|'
                             r'호주|캐나다)(?![a-z])', re.I)

_KOREAN_CITY_ALIASES = {
    '서울': '서울', '서울시': '서울', '서울특별시': '서울', 'seoul': '서울',
    '부산': '부산', '부산시': '부산', '부산광역시': '부산', 'busan': '부산',
    '인천': '인천', '인천시': '인천', '인천광역시': '인천', 'incheon': '인천',
    '대구': '대구', '대구시': '대구', '대구광역시': '대구', 'daegu': '대구',
    '대전': '대전', '대전시': '대전', '대전광역시': '대전', 'daejeon': '대전',
    '광주': '광주', '광주시': '광주', '광주광역시': '광주', 'gwangju': '광주',
    '울산': '울산', '울산시': '울산', '울산광역시': '울산', 'ulsan': '울산',
    '수원': '수원', '수원시': '수원', 'suwon': '수원',
    '세종': '세종', '세종시': '세종', 'sejong': '세종',
    '제주': '제주', '제주시': '제주', '제주도': '제주', 'jeju': '제주',
}


def city_tokens(value):
    """Canonical Korean city labels found in a free-text location string."""
    if not isinstance(value, str) or not value:
        return set()
    value = value.casefold()
    return {canonical for label, canonical in _KOREAN_CITY_ALIASES.items() if label in value}
_BRANCH_PATH = re.compile(r'/(?:events?|races?|clubs?|gyms?|locations?|branch(?:es)?|hotels?|venues?|'
                          r'studios?|affiliates?|boxes|results)(?:/|$)')
# A locale such as en-US can also be used by the Korean branch.
_FOREIGN_REGION = re.compile(r'/(?:us|uk|gb|jp|cn|de|sg|au|fr|tw|th|ca|nz|vn|hk)(?:/|$)')


def document_path_veto(url, *, rendering=False):
    try:
        path = decoded_path(url).rstrip('/')
    except (ValueError, TypeError, AttributeError):
        return 'invalid_url'
    if unquote(path) != path or re.search(r'[\x00-\x1f\x7f\ufffd]', path):
        return 'ambiguous_path'
    if re.search(r'/(?:login|sign-in|signin|captcha|paywall|challenge)(?:/|$)', path):
        return 'access_restricted'
    if re.search(r'/cdn-cgi(?:/|$)', path):
        return 'challenge'
    if re.search(r'/(?:athlete-profiles?|athletes?|results-by-person|leaderboards?/(?:members|athletes)|'
                 r'players?/profiles?|individual-results|results/(?:individual|person)|rankings?/(?:members|players))'
                 r'(?:/|$)|/(?:profiles?|leaderboards?)/[^/]+', path):
        return 'personal_data'
    if _BRANCH_PATH.search(path) and (FOREIGN_CITY.search(path) or _FOREIGN_REGION.search(path)):
        return 'foreign_branch'
    if host_matches(normalized_host(url), ('hyrox.com',)) and '/event/' in path:
        event = 'https://hyrox.com' + path
        if not event_slug(event) or not korean_slug(event):
            return 'foreign_event'
    if not rendering:
        if re.search(r'/_next/static(?:/|$)', path):
            return 'framework_asset'
        if re.search(r'\.(?:m?js|css|map|woff\d*|ttf|otf|eot|ttc)$', path):
            return 'static_asset'
    return None


def collection_denial(value, *, rendering=False):
    host = normalized_host(value)
    if not host:
        return 'invalid_url'
    if host_matches(host, COLLECT_DENIED):
        return 'denied_host'
    if '://' in value:
        return document_path_veto(value, rendering=rendering)
    return None


def search_denied(query):
    if not isinstance(query, str):
        return True
    normalized = unicodedata.normalize('NFKC', unquote(query))
    for token in re.sub(r'(?i)\bsite:\s+', 'site:', normalized).split():
        token = token.strip('"()\',').removeprefix('+')
        if token.startswith('-'):
            continue  # A negative site filter is not a search target.
        if token.lower().startswith('site:'):
            token = token[5:].strip('"\'').removeprefix('*.')
            if collection_denial(token if '://' in token else 'https://' + token):
                return True
        token = token.rstrip('.,')
        if '://' in token or re.fullmatch(r'[\w.-]+\.[a-zA-Z]{2,}(?::\d+)?(?:[/?#].*)?', token):
            if collection_denial(token if '://' in token else 'https://' + token):
                return True
    return False

# Additional shared platforms seen in discovery. Match labels, including
# country-specific variants, before considering any recorded ownership.
SHARED = re.compile(
    r'(?:^|[.-])(?:airbnb|agoda|expedia|hotels\w*|travelmyth|tripadvisor|'
    r'kayak|trip|trivago|klook|yanolja|goodchoice|myrealtrip|traveloka|'
    r'visitseoul|visitkorea|tourism|touristinfo|tourportal|'
    r'obud|saunaasia|findmy\w*|hyresult\w*|hyrox\w*|roxskin|daangn|coupang|'
    r'gmarket|carrot|tavily|gwangjunewsgic|wikipedia|wikimedia|namu|reddit|threads|twitter|'
    r'x|tiktok|linkedin|facebook|youtube|daum|kakao|'
    r'google|googleapis|googleusercontent|gstatic|amazonaws|cloudfront|'
    r'cloudflare|jsdelivr|github|githubusercontent|wordpress|blogspot|'
    r'blog\w*|news\w*|apis?\d*|cdn\d*|static|assets?|fonts?|maps?|search|'
    r'listings?|directories|directory|reviews?|portal|marketplace|aggregator|ota)(?:[.-]|$)')


# Match these families only at the registrable boundary. A venue may run
# its own booking subdomain. Short links without a brand label need exact domains.
_PLATFORM_LABELS = frozenset({
    'booking', 'feverup', 'hotelincn', 'interpark', 'interparktriple', 'kkday',
    'yeogi', 'tmon', 'wemakeprice', 'yelp', 'openstreetmap',
    'nomadotravel', 'lemon8-app', 'creatrip', 'mytravelnotes',
})


_THIRD_PARTY_DOMAINS = frozenset({
    'discoverseoulpass.com', 'crossfitlist.com', 'elwood5566.net', 'visitacity.com',
    'ktriptips.com', 'thesoulofseoul.net', 'tistory.com', 'medium.com', 'tumblr.com',
    'substack.com', 'brunch.co.kr',
})


def official_denial(value, *, directories=()):
    host = normalized_host(value)
    if collection_denial(value):
        return 'ineligible_source'
    domain = registrable_domain(host)
    if (SHARED.search(host) or domain in _THIRD_PARTY_DOMAINS or domain in directories
            or any('.'.join(host.split('.')[i:]) in directories for i in range(host.count('.') + 1))
            or domain.partition('.')[0] in _PLATFORM_LABELS or host_matches(host, ('kko.to',))):
        return 'shared_host'
    return None
