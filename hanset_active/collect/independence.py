"""Offline comparison of stored source identities and recorded ownership."""
import json
from collections import defaultdict
from itertools import product
from urllib.parse import urlsplit

from hanset_active.crawl_policy import NAVER_DOMAINS
from hanset_active.util.urls import is_excluded
from hanset_active.venues import is_article_title

from . import CollectError
from .config import official_site
from .plan import identity
from .promotion_policy import domain_host, inferred_domain, source_identity


def _covers(domain, host):
    return host == domain or host.endswith('.' + domain)


def _owned_domains(urls, domains, *, reviewed_domains, testing):
    result = set()
    roots = ('https://' + domain.lower().rstrip('.') for domain in domains
             if isinstance(domain, str) and domain_host(domain.lower().rstrip('.')))
    for url in (*urls, *roots):
        try:
            canonical = source_identity(url, 'web')
            if official_site(canonical):
                host = urlsplit(canonical).hostname.rstrip('.')
                if domain_host(host):
                    inferred = inferred_domain(canonical, testing=testing)
                    result.add(inferred or host)
                    if inferred is None:
                        # Use reviewed parent domains for suffixes we cannot infer.
                        result.update(domain for domain in reviewed_domains if _covers(domain, host))
        except (CollectError, ValueError, TypeError):
            continue
    return result


def _ownership(targets, venues, *, reviewed_domains, testing):
    components = {}

    def join(domains):
        combined = domains.union(*(components.get(domain, ()) for domain in domains))
        for domain in combined:
            components[domain] = combined

    by_venue = defaultdict(set)
    for target in targets:
        if not target.get('manual_identity_ambiguous'):
            by_venue[identity(target)].update(
                _owned_domains(target['official_urls'], target['domains'],
                               reviewed_domains=reviewed_domains, testing=testing))
    # A venue closure does not make its recorded domains independent.
    for venue in venues:
        if is_article_title(venue['name']) or is_excluded(venue['name'], venue['venue_key']):
            continue
        domains = venue.get('domains')
        if isinstance(domains, str):
            try:
                domains = json.loads(domains)
            except ValueError:
                domains = []
        urls = list(venue.get('first_party_urls', ()))
        website = venue.get('website')
        if isinstance(website, str) and website.lower().startswith('http://'):
            # Legacy venue websites supply ownership only. Evidence still requires HTTPS.
            website = 'https://' + website[len('http://'):]
        if website:
            urls.append(website)
        by_venue[identity(venue)].update(
            _owned_domains(urls, domains if isinstance(domains, list) else (),
                           reviewed_domains=reviewed_domains, testing=testing))

    join(NAVER_DOMAINS)
    for domains in by_venue.values():
        join(domains)
    return components


class Independence:
    def __init__(self, policy, *, targets=(), venues=(), testing=False):
        self.testing = testing
        reviewed_domains = {row['registrable_domain'] for row in policy['approvals']}
        self.owners = _ownership(targets, venues, reviewed_domains=reviewed_domains, testing=testing)
        by_url = defaultdict(list)
        for row in policy['approvals']:
            by_url[row['source_url']].append(row)
        self.exact = {url: rows[0] for url, rows in by_url.items() if len(rows) == 1}
        self.ambiguous = {url for url, rows in by_url.items() if len(rows) > 1}
        self.origins = defaultdict(lambda: defaultdict(set))
        # Include duplicate URL rows in domain inference so conflicting
        # origins remain visible to other endpoints on the reviewed domain.
        for row in policy['approvals']:
            self.origins[identity(row)][row['registrable_domain']].add(row['document_origin_group'])

    def describe(self, claim, approval):
        """Materialize pair inputs once per claim, including both receipt endpoints."""
        from .revocations import veto
        if claim.get('policy_revoked') or veto(claim):
            return None, 'invalid_source_url'
        kind = claim['source_kind']
        urls = []
        for key in ('requested_url', 'final_url'):
            url = claim.get(key)
            if url is None:
                url = claim['source_url']
            try:
                urls.append(source_identity(url, kind, review_only=kind == 'web'))
            except (CollectError, ValueError, TypeError):
                return None, 'invalid_source_url'

        if approval and approval['source_url'] != urls[0]:
            return None, 'source_approval_identity_mismatch'
        venue = identity(claim)
        reviewed = self.origins.get(venue, {})
        boundaries, owners, groups = set(), set(), set()
        for url in dict.fromkeys(urls):
            host = urlsplit(url).hostname.rstrip('.')
            if url in self.ambiguous:
                return None, 'ambiguous_source_approval'
            exact = self.exact.get(url)
            if exact and (identity(exact) != venue or exact['source_kind'] != kind):
                return None, 'venue_approval_mismatch'
            # Keep every applicable reviewed boundary for conservative pair comparisons.
            covered = {domain for domain in reviewed if _covers(domain, host)}
            if not covered:
                inferred = inferred_domain(url, testing=self.testing)
                if inferred is None:
                    return None, 'source_domain_unreviewed'
                covered.add(inferred)
            elif not domain_host(host):
                return None, 'invalid_source_url'
            boundaries.update(covered)
            labels = host.split('.')
            endpoint_owners = set()
            for index in range(len(labels)):
                endpoint_owners.update(self.owners.get('.'.join(labels[index:]), ()))
            owners.update(endpoint_owners)
            if exact:
                groups.add(exact['document_origin_group'])
            else:
                inferred_groups = {
                    group for domain, domain_groups in reviewed.items()
                    if domain in covered or any(_covers(domain, alias) for alias in endpoint_owners)
                    for group in domain_groups}
                if len(inferred_groups) > 1:
                    return None, 'source_origin_ambiguous'
                groups.update(inferred_groups)
        return {'urls': urls, 'domains': boundaries, 'owners': owners, 'origins': groups}, None

    @staticmethod
    def pair(left, right):
        return Independence.evaluate_pair(left, right)[0]

    @staticmethod
    def evaluate_pair(left, right):
        """Return the original rationale or all applicable vetoes for an eligible pair."""
        a, b = left['source_relationships'], right['source_relationships']
        vetoes = []
        if left['source_kind'] == right['source_kind'] == 'instagram':
            vetoes.append('no_web_source')
        if set(a['urls']).intersection(b['urls']):
            vetoes.append('shared_endpoint')
        if a['owners'] & b['owners']:
            vetoes.append('shared_owner')
        if a['origins'] & b['origins']:
            vetoes.append('shared_document_origin')
        if any(_covers(first, second) or _covers(second, first)
               for first, second in product(a['domains'], b['domains'])):
            vetoes.append('overlapping_domain')
        if left.get('content_hash') and left['content_hash'] == right.get('content_hash'):
            vetoes.append('same_content_hash')
        if vetoes:
            return None, vetoes
        approvals = sorted((item['approval'] for item in (left, right) if item['approval']),
                           key=lambda row: row['source_url'])
        return {'claim_ids': sorted([left['claim_id'], right['claim_id']]),
                'source_urls': sorted([a['urls'][0], b['urls'][0]]),
                'source_approvals': [
                    {'source_url': row['source_url'], 'authority': 'review_only' if row.get('review_only') else 'official'}
                    for row in approvals],
                'registrable_domains': sorted(a['domains'] | b['domains']),
                'document_origin_groups': sorted(a['origins'] | b['origins']),
                'web_source_required': True}, []
