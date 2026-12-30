"""Track which current input still grants a fetched page its evidence binding."""
from collections import defaultdict
import json

from hanset_active.util.urls import registrable_domain

from . import revocations
from .targets import branch_destination, canonical_requested_url, fetch_url_allowed

SCHEMA = '''
CREATE TABLE IF NOT EXISTS inventory_retirements (
    scope TEXT NOT NULL, receipt_id TEXT NOT NULL REFERENCES receipts(receipt_id),
    PRIMARY KEY(scope,receipt_id)
);
CREATE TABLE IF NOT EXISTS web_search_grants (
    scope TEXT NOT NULL, grant_id TEXT NOT NULL, urls_json TEXT NOT NULL,
    PRIMARY KEY (scope, grant_id)
);
CREATE TABLE IF NOT EXISTS web_receipt_scopes (
    scope TEXT NOT NULL, receipt_id TEXT NOT NULL REFERENCES receipts(receipt_id),
    parent_url TEXT, binding_current INTEGER NOT NULL,
    PRIMARY KEY (scope, receipt_id)
);
CREATE INDEX IF NOT EXISTS web_receipt_scopes_by_receipt ON web_receipt_scopes(receipt_id, binding_current);
'''


def record_receipt_scope(db, scope, receipt_id, parent_url):
    receipt = db.execute('SELECT * FROM receipts WHERE receipt_id=?', (receipt_id,)).fetchone()
    if not receipt or revocations.blocked(db, dict(receipt, parent_url=parent_url), scope):
        return False
    db.execute('DELETE FROM inventory_retirements WHERE scope=? AND receipt_id=?', (scope, receipt_id))
    db.execute('INSERT OR IGNORE INTO web_grant_parents VALUES (?,?,?)', (scope, receipt_id, parent_url or ''))
    db.execute('''INSERT INTO web_receipt_scopes VALUES (?,?,?,1)
        ON CONFLICT(scope,receipt_id) DO UPDATE SET binding_current=1,
        parent_url=CASE WHEN web_receipt_scopes.binding_current AND web_receipt_scopes.parent_url IS NULL
                        THEN NULL ELSE excluded.parent_url END''', (scope, receipt_id, parent_url))
    return True


class WebGrants:
    def __init__(self, db, scope, *, complete, disabled, testing):
        self.db, self.scope, self.testing = db, scope, testing
        self.complete, self.disabled = complete, disabled
        self.searches = set()
        self.pending = defaultdict(list)
        self.restored = set()
        self.rejected = set()

    def search_urls(self, grant, urls):
        self.searches.add(grant)
        if urls is None:
            row = self.db.execute('SELECT urls_json FROM web_search_grants WHERE scope=? AND grant_id=?',
                                  (self.scope, grant)).fetchone()
            return [u for u in json.loads(row[0]) if not revocations.target_revoked(self.db, u, self.scope)] if row else []
        urls = [u for u in urls if not revocations.target_revoked(self.db, u, self.scope)]
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO web_search_grants VALUES (?,?,?)',
                            (self.scope, grant, json.dumps(urls)))
        return urls

    def reconcile(self, jobs, inventory=None, reviews=(), *, recovery=False):
        with self.db:
            revocations.enforce(self.db, (inventory or {}).get('directory_domains', ()))
        if inventory and (inventory.get('db_status', 'ok') != 'ok' or inventory.get('targets_status') == 'invalid'):
            self.complete = False
        roots = defaultdict(list)
        owners = defaultdict(set)
        for job in jobs:
            owners[job['requested_url']].add((job['venue_id'], job['venue_key']))
            roots[(job['requested_url'], job['venue_id'], job['venue_key'])].append(job)
        from .official_review import OfficialReview
        from .store import FULL_HASH_VERSION

        review = OfficialReview(inventory) if inventory and self.complete and self.scope == 'default' else None
        prior = (inventory or {}).get('previous_authorization', [])
        previous = {(r['venue_id'], r['venue_key']): r for r in prior}
        old_owners = defaultdict(set)
        for target in prior:
            for url in target['official_urls']:
                old_owners[canonical_requested_url(url, testing=self.testing, historical=True)].add(
                    (target['venue_id'], target['venue_key']))
        tracked = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='inventory_retirements'").fetchone()
        markers = {r[0] for r in self.db.execute(
            'SELECT receipt_id FROM inventory_retirements WHERE scope=?', (self.scope,))} if tracked else set()
        retired, proven, restore = [], [], []
        rows = self.db.execute('''SELECT r.*, s.parent_url,s.binding_current AS active FROM web_receipt_scopes s
            JOIN receipts r USING(receipt_id) WHERE s.scope=?''', (self.scope,))
        for receipt in rows:
            venue = receipt['venue_id'], receipt['venue_key']
            if revocations.blocked(self.db, receipt, self.scope):
                self.rejected.add(receipt['receipt_id'])
                continue
            if not self.complete and venue not in self.disabled:
                if not receipt['active'] or not receipt['binding_current']:
                    self.rejected.add(receipt['receipt_id'])
                continue
            if recovery and not receipt['authorization_json']:
                # A live search may still refresh a third-party grant. Recovery
                # only evaluates evidence which can back an official change.
                continue
            source = receipt['parent_url'] or receipt['requested_url']
            rid = receipt['receipt_id']
            candidates = roots.get((source, *venue), ())
            job = next((j for j in candidates if self._matches(receipt, j)), None)
            if (not job and review and venue in previous and owners[source] == old_owners[source] == {venue}
                    and (source, *venue) not in reviews and len(candidates) == 1):
                if revocations.transition(self.db, receipt, candidates[0], previous[venue],
                                          review.targets.get(venue), review, self.scope):
                    job = candidates[0]
            if not job:
                if receipt['active']:
                    retired.append(rid)
                    if (tracked and self.complete and not owners[source] and receipt['binding_current']
                            and receipt['authorization_json'] and (source, *venue) not in reviews):
                        proven.append(rid)
                self.rejected.add(rid)
                continue
            if receipt['active'] and receipt['binding_current']:
                continue
            target = review.targets.get(venue) if review else None
            if (not target or owners[source] != {venue} or not job['dispatchable'] or not receipt['authorization_json']
                    or receipt['parent_url'] or receipt['hash_version'] != FULL_HASH_VERSION
                    or receipt['source_url'] != job['url'] or receipt['identity_mode'] != job.get('identity_mode')
                    or receipt['final_url'] != source or not review.reason(target, source)):
                self.rejected.add(rid)
                continue
            key = (source, *venue)
            if rid in markers and not receipt['active'] and key not in reviews:
                restore.append(rid)
            else:
                self.pending[key].append((rid, job))
        with self.db:
            if tracked:
                self.db.executemany('INSERT OR IGNORE INTO inventory_retirements VALUES (?,?)',
                                    ((self.scope, rid) for rid in proven))
            self._restore(restore)
            if self.complete:
                saved = self.db.execute('SELECT grant_id FROM web_search_grants WHERE scope=?', (self.scope,))
                expired = set(row[0] for row in saved) - self.searches
                self.db.executemany('DELETE FROM web_search_grants WHERE scope=? AND grant_id=?',
                                    ((self.scope, grant) for grant in expired))
            self.db.executemany('UPDATE web_receipt_scopes SET binding_current=0 WHERE scope=? AND receipt_id=?',
                                ((self.scope, receipt_id) for receipt_id in retired))
            self.db.executemany('''UPDATE receipts SET binding_current=0 WHERE receipt_id=? AND NOT EXISTS (
                SELECT 1 FROM web_receipt_scopes WHERE receipt_id=? AND binding_current=1)''',
                                ((receipt_id, receipt_id) for receipt_id in retired))

    def _restore(self, ids):
        for rid in ids:
            receipt = self.db.execute('SELECT * FROM receipts WHERE receipt_id=?', (rid,)).fetchone()
            if revocations.blocked(self.db, receipt, self.scope):
                continue
            self.db.execute('UPDATE web_receipt_scopes SET binding_current=1 WHERE scope=? AND receipt_id=?',
                            (self.scope, rid))
            self.db.execute('UPDATE receipts SET binding_current=1 WHERE receipt_id=?', (rid,))
            self.db.execute('DELETE FROM inventory_retirements WHERE scope=? AND receipt_id=?', (self.scope, rid))
            from .source_metrics import count
            count('own_site', receipt['requested_url'], receipt['final_url'])
            self.restored.add(rid)

    def verify(self, row):
        key = row['requested_url'], row['venue_id'], row['venue_key']
        ids = [rid for rid, job in self.pending.get(key, ())
               if row['final_url'] == key[0] and row['url'] == job['url']
               and row['source_authorization'] == job['source_authorization']]
        with self.db:
            self._restore(ids)

    def _matches(self, receipt, job):
        if revocations.blocked(self.db, receipt, self.scope):
            return False
        final = receipt['final_url']
        scope = job['scope_domains'] & {registrable_domain(job['url'])}
        if (not fetch_url_allowed(final, scope, testing=self.testing)
                or not branch_destination(job, receipt['requested_url'], final)):
            return False
        auth = job['source_authorization']
        if receipt['parent_url']:
            return bool(auth and fetch_url_allowed(receipt['requested_url'], scope, testing=self.testing))
        stored = revocations.effective_auth(self.db, receipt, self.scope)
        return stored == ({**auth, 'final_url': final} if auth else None)

