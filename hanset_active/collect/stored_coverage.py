"""Review saved subpage leads and direct evidence without scheduling a fetch.

A child receipt records how a URL was discovered. It never inherits its
parent's approval. Only an exactly approved root may contribute evidence.
"""
from collections import Counter
from datetime import timedelta
import json
from urllib.parse import urlsplit

from hanset_active.util.urls import registrable_domain

from .changes import FIELDS
from .diagnostic_db import ledger
from .official_review import _canonical, _public, direct_evidence
from .plan import identity
from .promotion import timestamp
from .store import FULL_HASH_VERSION, read_claims
from .targets import source_authorization


def _child(parent, url):
    # Keep the approved host and entire property path. A public facility needs
    # separate direct evidence, which an unapproved child cannot provide.
    if _public(registrable_domain(parent)) or _canonical(url) != url:
        return False
    root, child = urlsplit(parent), urlsplit(url)
    prefix = root.path.rstrip('/') + '/'
    return (root.netloc == child.netloc and child.path.startswith(prefix)
            and child.path[len(prefix):] in {
                'price', 'prices', 'pricing', 'fee', 'fees', 'hours', 'closure', 'closures'})


def inspect_saved(settings, approved, targets, now):
    """Return counts per unambiguous, approved mapping. Never return values."""
    if not approved:
        return {}
    registered = {url for target in targets.values() for url in target['official_urls']}
    result = {key: {'subpages_for_review': 0, 'direct_claims': Counter()} for key in approved}
    with ledger(settings.data_dir / 'collector.sqlite3') as db:
        if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_receipt_scopes'").fetchone():
            return {}
        # Select newest before filtering so that redirects, revoked bindings
        # and empty responses cannot resurrect an older, more favorable claim.
        saved = db.execute("""SELECT r.*,s.parent_url FROM receipts r
            JOIN web_receipt_scopes s USING(receipt_id)
            WHERE r.rowid IN (SELECT max(rowid) FROM receipts WHERE source_kind='web'
                              GROUP BY requested_url)
              AND r.hash_version=? AND r.binding_current=1 AND r.final_url=r.requested_url
              AND r.source_url=r.requested_url AND s.binding_current=1 AND s.scope='default'""",
                           (FULL_HASH_VERSION,))
        current_roots, leads = set(), []
        for receipt in saved:
            key = identity(receipt)
            if key not in approved:
                continue
            created = timestamp(receipt['created_at'])
            if not created or not timedelta() <= now - created <= timedelta(days=90):
                continue
            url, parent = receipt['requested_url'], receipt['parent_url']
            if parent is not None:
                if parent in approved[key] and url not in registered and _child(parent, url):
                    leads.append((key, parent))
                continue
            if url not in approved[key]:
                continue
            auth = source_authorization(targets[key], url)
            if not auth or not receipt['authorization_json'] or json.loads(receipt['authorization_json']) != auth:
                continue
            current_roots.add((key, url))
            for claim in read_claims(db, receipt_id=receipt['receipt_id']):
                if (identity(claim) == key and claim['source_url'] == url
                        and claim['content_hash'] == receipt['content_hash']
                        and claim['source_authorization'] == auth and claim['field'] in FIELDS
                        and direct_evidence(claim, now)):
                    result[key]['direct_claims'][claim['field']] += 1
        for key, parent in leads:
            if (key, parent) in current_roots:
                result[key]['subpages_for_review'] += 1
    return result
