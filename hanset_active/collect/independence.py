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


def _owned_domains(urls, domains, *, testing):
    result = set()
    roots = ('https://' + domain.lower().rstrip('.') for domain in domains
             if isinstance(domain, str) and domain_host(domain.lower().rstrip('.')))
    for url in (*urls, *roots):
        try:
            canonical = source_identity(url, 'web')
            if official_site(canonical):
                host = urlsplit(canonical).hostname.rstrip('.')
                if domain_host(host):
                    result.add(inferred_domain(canonical, testing=testing) or host)
        except (CollectError, ValueError, TypeError):
            continue
    return result


def _ownership(targets, venues, *, testing):
    components = {}

    def join(domains):
        combined = domains.union(*(components.get(domain, ()) for domain in domains))
        for domain in combined:
            components[domain] = combined

    join(NAVER_DOMAINS)
    for target in targets:
        if not target.get('manual_identity_ambiguous'):
            join(_owned_domains(target['official_urls'], target['domains'], testing=testing))
    for venue in venues:
        if (venue['state'] == 'closed' or is_article_title(venue['name'])
                or is_excluded(venue['name'], venue['venue_key'])):
            continue
        domains = venue.get('domains')
        if isinstance(domains, str):
            try:
                domains = json.loads(domains)
            except ValueError:
                domains = []
        join(_owned_domains([venue['website']] if venue.get('website') else (),
                            domains if isinstance(domains, list) else (), testing=testing))
    return components


class Independence:
    def __init__(self, policy, *, targets=(), venues=(), testing=False):
        self.testing = testing
        self.owners = _ownership(targets, venues, testing=testing)
        by_url = defaultdict(list)
        for row in policy['approvals']:
            by_url[row['source_url']].append(row)
        self.exact = {url: rows[0] for url, rows in by_url.items() if len(rows) == 1}
        self.ambiguous = {url for url, rows in by_url.items() if len(rows) > 1}
        self.origins = defaultdict(lambda: defaultdict(set))
        for row in self.exact.values():
            self.origins[identity(row)][row['registrable_domain']].add(row['document_origin_group'])

    def describe(self, claim, approval):
        """Materialize pair inputs once per claim, including both receipt endpoints."""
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
        boundaries, owners, exact_groups = set(), set(), set()
        for url in dict.fromkeys(urls):
            host = urlsplit(url).hostname.rstrip('.')
            if url in self.ambiguous:
                return None, 'ambiguous_source_approval'
            exact = self.exact.get(url)
            if exact:
                if identity(exact) != venue or exact['source_kind'] != kind:
                    return None, 'venue_approval_mismatch'
                exact_groups.add(exact['document_origin_group'])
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
            for index in range(len(labels)):
                owners.update(self.owners.get('.'.join(labels[index:]), ()))

        if approval:
            groups = {approval['document_origin_group']} | exact_groups
        else:
            groups = exact_groups or {
                group for domain, domain_groups in reviewed.items()
                if domain in boundaries or any(_covers(domain, alias) for alias in owners)
                for group in domain_groups}
            if len(groups) > 1:
                return None, 'source_origin_ambiguous'
        return {'urls': urls, 'domains': boundaries, 'owners': owners, 'origins': groups}, None

    @staticmethod
    def pair(left, right):
        """Hashes, redirects and known relationships can rule out agreement."""
        if left['source_kind'] == right['source_kind'] == 'instagram':
            return None
        a, b = left['source_relationships'], right['source_relationships']
        if (set(a['urls']).intersection(b['urls']) or a['origins'] & b['origins']
                or a['owners'] & b['owners']):
            return None
        if any(_covers(first, second) or _covers(second, first)
               for first, second in product(a['domains'], b['domains'])):
            return None
        if left.get('content_hash') and left['content_hash'] == right.get('content_hash'):
            return None
        approvals = sorted((item['approval'] for item in (left, right) if item['approval']),
                           key=lambda row: row['source_url'])
        return {'claim_ids': sorted([left['claim_id'], right['claim_id']]),
                'source_urls': sorted([a['urls'][0], b['urls'][0]]),
                'source_approvals': [
                    {'source_url': row['source_url'], 'authority': 'review_only' if row.get('review_only') else 'official'}
                    for row in approvals],
                'registrable_domains': sorted(a['domains'] | b['domains']),
                'document_origin_groups': sorted(a['origins'] | b['origins']),
                'web_source_required': True}
