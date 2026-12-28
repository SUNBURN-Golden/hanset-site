"""Shared offline host veto for official review and Twin identity."""
import re

from hanset_active.util.urls import registrable_domain
from .config import official_site
from .promotion_policy import domain_host

# Additional shared platforms seen in discovery. Match labels, including
# country-specific variants, before considering any recorded ownership.
SHARED = re.compile(
    r'(?:^|[.-])(?:airbnb|agoda|expedia|hotels\w*|travelmyth|tripadvisor|'
    r'kayak|trip|trivago|klook|yanolja|goodchoice|myrealtrip|traveloka|'
    r'visitseoul|visitkorea|tourism|touristinfo|tourportal|'
    r'obud|saunaasia|findmy\w*|hyresult\w*|hyrox\w*|roxskin|daangn|coupang|'
    r'gmarket|carrot|tavily|gwangjunewsgic|wikipedia|wikimedia|namu|reddit|threads|twitter|'
    r'x|tiktok|linkedin|facebook|youtube|instagram|naver|pstatic|daum|kakao|'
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

# Exact normalized venue names and key stems, independent of the candidate host.
DIRECTORY_IDENTITIES = frozenset({'crossfitlist', 'crossfitlistcom'})


def excluded_host(host, *, profile=None):
    """One-way veto only. A passing host is never proof of ownership."""
    host = host.lower().rstrip('.')
    domain = registrable_domain(host)
    return (not domain_host(host) or bool(SHARED.search(host))
            or domain in _THIRD_PARTY_DOMAINS or domain.partition('.')[0] in _PLATFORM_LABELS
            or host == 'kko.to' or host.endswith('.kko.to')
            or not official_site('https://' + host, profile=profile))
