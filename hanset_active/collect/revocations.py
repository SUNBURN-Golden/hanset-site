"""Durable policy decisions. Ordinary inventory retirement remains reversible."""
import json

from ..db import deterministic_id
from .. import source_revocations as decisions
from ..util.source_policy import POLICY_VERSION, collection_denial
from .config import official_site

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_revocations (
    revocation_id TEXT PRIMARY KEY, subject_kind TEXT NOT NULL, subject_key TEXT NOT NULL,
    scope TEXT NOT NULL, reason_code TEXT NOT NULL, policy_version TEXT NOT NULL,
    effective_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, maintenance_id TEXT NOT NULL,
    UNIQUE(subject_kind,subject_key,scope,policy_version)
);
CREATE TABLE IF NOT EXISTS temporary_web_history (
    scope TEXT NOT NULL, url_hash TEXT NOT NULL, content_hash TEXT, disposition TEXT NOT NULL,
    observed_at TEXT NOT NULL, PRIMARY KEY(scope,url_hash)
);
CREATE TABLE IF NOT EXISTS web_grant_parents (
    scope TEXT NOT NULL, receipt_id TEXT NOT NULL REFERENCES receipts, parent_url TEXT NOT NULL,
    PRIMARY KEY(scope,receipt_id,parent_url)
);
CREATE TABLE IF NOT EXISTS binding_transitions (
    receipt_id TEXT NOT NULL REFERENCES receipts, scope TEXT NOT NULL, prior_hash TEXT NOT NULL,
    current_hash TEXT NOT NULL, policy_version TEXT NOT NULL, proof_key TEXT NOT NULL,
    PRIMARY KEY(receipt_id,scope,prior_hash)
);
CREATE TABLE IF NOT EXISTS web_change_evidence (
    observation_id TEXT NOT NULL REFERENCES web_change_observations,
    receipt_id TEXT NOT NULL REFERENCES receipts, claim_id TEXT REFERENCES claims,
    scope TEXT NOT NULL, value_key TEXT NOT NULL, policy_version TEXT NOT NULL,
    PRIMARY KEY(observation_id,receipt_id,value_key)
);
CREATE INDEX IF NOT EXISTS evidence_receipt ON web_change_evidence(receipt_id);
CREATE TABLE IF NOT EXISTS publication_revocations (
    request_id TEXT NOT NULL, generation_digest TEXT NOT NULL, change_id TEXT NOT NULL,
    policy_version TEXT NOT NULL, reason_code TEXT NOT NULL,
    PRIMARY KEY(request_id,generation_digest,change_id)
);
CREATE TABLE IF NOT EXISTS publication_evidence (
    request_id TEXT NOT NULL, generation_digest TEXT NOT NULL, change_id TEXT NOT NULL,
    policy_version TEXT NOT NULL, PRIMARY KEY(request_id,change_id)
);
"""


def available(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='source_revocations'").fetchone())


def revoked(db, kind, key, scope='default'):
    return bool(key and available(db) and db.execute(
        "SELECT 1 FROM source_revocations WHERE subject_kind=? AND subject_key=? AND scope IN ('*',?)",
        (kind, key, scope)).fetchone())


def veto(row, directories=()):
    row = dict(row)
    if row.get('source_kind', 'web') != 'web':
        return None
    auth = row.get('source_authorization')
    urls = set()
    if row.get('authorization_json'):
        try:
            auth = json.loads(row['authorization_json'])
        except (TypeError, ValueError):
            return 'invalid_authorization'
    if auth is not None or row.get('authorization_json'):
        if not isinstance(auth, dict):
            return 'invalid_authorization'
        for key in ('source_identity', 'requested_url', 'final_url'):
            if not isinstance(auth.get(key), str):
                return 'invalid_authorization'
            urls.add(auth[key])
    for field in ('url', 'requested_url', 'source_url', 'source_identity', 'final_url', 'parent_url', 'fetch_url'):
        value = row.get(field)
        if value:
            if not isinstance(value, str):
                return 'invalid_url'
            urls.add(value)
    # Collection denials take precedence even when another endpoint is shared.
    for url in sorted(urls):
        if reason := collection_denial(url):
            return reason
    own = auth or row.get('source_type') == 'own_site' and row.get('binding_current') == 1
    if own and any(not official_site(u, directories=directories) for u in urls):
        return 'shared_host'
    return None


target_key = decisions.key


def target_revoked(db, url, scope='default'):
    return bool(url and (decisions.denied(db, url) or revoked(db, 'target', target_key(url), scope)))


def blocked(db, row, scope='default'):
    row = dict(row)
    if veto(row):
        return True
    if row.get('source_kind', 'web') != 'web':
        return False
    urls = [row.get(k) for k in ('url', 'source_url', 'source_identity', 'requested_url', 'final_url', 'parent_url', 'fetch_url')]
    auth = row.get('source_authorization')
    if row.get('authorization_json'):
        auth = json.loads(row['authorization_json'])  # checked by veto()
    if auth:
        urls.extend(auth[k] for k in ('source_identity', 'requested_url', 'final_url'))
    if decisions.denied(db, *urls):
        return True
    if not available(db) or not db.execute('SELECT 1 FROM source_revocations LIMIT 1').fetchone():
        return False
    return bool(revoked(db, 'receipt', row.get('receipt_id'), scope)
                or revoked(db, 'claim', row.get('claim_id'), scope)
                or any(u and revoked(db, 'target', target_key(u), scope) for u in urls))


def mark(db, kind, key, reason, scope='*', maintenance_id=POLICY_VERSION):
    if not key:
        return
    db.execute("""INSERT OR IGNORE INTO source_revocations
        (revocation_id,subject_kind,subject_key,scope,reason_code,policy_version,maintenance_id)
        VALUES (?,?,?,?,?,?,?)""",
        (deterministic_id(kind, key, scope, POLICY_VERSION), kind, key, scope, reason, POLICY_VERSION, maintenance_id))


def revoke_receipt(db, rid, reason, *, scope='*', maintenance_id=POLICY_VERSION):
    """Caller owns the transaction. Never delete the old receipt or claim."""
    mark(db, 'receipt', rid, reason, scope, maintenance_id)
    db.execute("""UPDATE web_receipt_scopes SET binding_current=0
        WHERE receipt_id=? AND (scope=? OR ?='*') AND binding_current=1""", (rid, scope, scope))
    db.execute("DELETE FROM inventory_retirements WHERE receipt_id=? AND (scope=? OR ?='*')", (rid, scope, scope))
    remaining = db.execute(
        'SELECT 1 FROM web_receipt_scopes WHERE receipt_id=? AND binding_current=1', (rid,)).fetchone()
    if not remaining:
        db.execute('UPDATE receipts SET binding_current=0 WHERE receipt_id=? AND binding_current IS NOT 0', (rid,))
    elif scope != 'default':
        return
    db.execute("""UPDATE reconfirm_attempts SET outcome='failed', reason='source_unavailable',
        finished_at=CURRENT_TIMESTAMP,lease_until=NULL,retry_at=NULL WHERE receipt_id=? AND outcome='reserved'""", (rid,))
    for claim, in db.execute('SELECT claim_id FROM claims WHERE receipt_id=?', (rid,)):
        mark(db, 'claim', claim, reason, scope, maintenance_id)
    db.execute("""UPDATE fact_candidates SET review_state='evidence_hold'
        WHERE review_state!='evidence_hold' AND candidate_id IN (
          SELECT candidate_id FROM fact_candidate_claims JOIN claims USING(claim_id) WHERE receipt_id=?)
        AND NOT EXISTS (SELECT 1 FROM fact_candidate_claims f JOIN claims c USING(claim_id)
          JOIN receipts r USING(receipt_id) WHERE f.candidate_id=fact_candidates.candidate_id
          AND c.source_type='own_site' AND r.binding_current=1 AND r.authorization_json IS NOT NULL
          AND EXISTS (SELECT 1 FROM web_receipt_scopes s WHERE s.receipt_id=r.receipt_id
                      AND s.scope='default' AND s.binding_current=1))""", (rid,))


def revoke_target(db, url, reason):
    """A newly discovered prohibited destination also invalidates prior successful reads."""
    mark(db, 'target', target_key(url), reason)
    for rid, in db.execute("""SELECT receipt_id FROM receipts WHERE source_kind='web'
            AND (requested_url=? OR final_url=?)""", (url, url)).fetchall():
        revoke_receipt(db, rid, reason)
    _parents(db)


def _parents(db):
    # Only the dependent edge is lost when a direct grant or another live
    # parent independently authorizes the same receipt.
    for row in db.execute("""SELECT * FROM web_receipt_scopes
            WHERE parent_url IS NOT NULL AND binding_current=1""").fetchall():
        parent, rid, scope = row['parent_url'], row['receipt_id'], row['scope']
        if not target_revoked(db, parent, scope):
            continue
        alternatives = db.execute("""SELECT parent_url FROM web_grant_parents
            WHERE receipt_id=? AND scope=? ORDER BY parent_url""", (rid, scope))
        replacement = next((url for url, in alternatives if not target_revoked(db, url, scope)), None)
        if replacement is None:
            revoke_receipt(db, rid, 'denied_parent', scope=scope)
        else:
            db.execute('UPDATE web_receipt_scopes SET parent_url=? WHERE scope=? AND receipt_id=?',
                       (replacement or None, scope, rid))


def enforce(db, directories=()):
    if not available(db):
        return
    _, decisions_by_key = decisions.snapshot(decisions.directory(db))
    for key, code in decisions_by_key.items():
        mark(db, 'target', key, code)
    retired = {r[0] for r in db.execute("SELECT subject_key FROM source_revocations WHERE subject_kind='target'")}
    for row in db.execute("SELECT * FROM receipts WHERE source_kind='web'").fetchall():
        reason = veto(row, directories)
        if retired and any(row[k] and target_key(row[k]) in retired for k in ('requested_url','source_url','final_url')):
            reason = 'source_revoked'
        if reason or revoked(db, 'receipt', row['receipt_id'], '*'):
            revoke_receipt(db, row['receipt_id'], reason or 'policy_revoked')
            if row['requested_url'] and row['final_url'] and collection_denial(row['final_url']) in decisions.CONFIRMED:
                mark(db, 'target', target_key(row['requested_url']), reason)
    _parents(db)


def _proof(db, row, scope):
    proof = db.execute("""SELECT r.venue_id,r.venue_key,r.source_url,r.requested_url,r.final_url,
            r.content_hash,r.hash_version,r.identity_mode,r.authorization_json,s.parent_url
        FROM receipts r JOIN web_receipt_scopes s USING(receipt_id)
        WHERE r.receipt_id=? AND s.scope=?""", (row['receipt_id'], scope)).fetchone()
    return deterministic_id(row['receipt_id'], scope, *proof) if proof else None


def effective_auth(db, row, scope='default'):
    row = dict(row)
    raw = row.get('authorization_json')
    if not raw:
        return None
    try:
        auth = json.loads(raw)
        if not isinstance(auth, dict):
            return None
    except (TypeError, ValueError):
        return None
    if available(db):
        hit = db.execute("""SELECT current_hash, proof_key FROM binding_transitions
            WHERE receipt_id=? AND scope=? AND prior_hash=? AND policy_version=?""",
            (row.get('receipt_id'), scope, auth.get('target_fingerprint'), POLICY_VERSION)).fetchone()
        if hit and hit[1] == _proof(db, row, scope):
            auth['target_fingerprint'] = hit[0]
    return auth


def transition(db, receipt, job, before, after, review, scope):
    """Only the exact, independently reconstructed old set may prove policy-only removal."""
    from .store import FULL_HASH_VERSION
    from .targets import target_fingerprint, canonical_requested_url
    rid, source = receipt['receipt_id'], receipt['requested_url']
    if (not before or not after or scope != 'default' or not receipt['binding_current']
            or not receipt['active'] or receipt['parent_url'] or not job['dispatchable']
            or not receipt['authorization_json'] or not job['source_authorization']
            or receipt['hash_version'] != FULL_HASH_VERSION or receipt['source_url'] != job['url']
            or receipt['identity_mode'] != job.get('identity_mode') or receipt['final_url'] != source
            or receipt['disposition'] not in ('applied', 'rules_only')
            or blocked(db, receipt, scope) or not review.reason(after, source)
            or any(before[k] != after[k] or after[k] != receipt[k] for k in ('venue_id','venue_key'))):
        return False
    old = effective_auth(db, receipt, scope)
    new = job['source_authorization']
    if not old or any(old.get(k) != source or new.get(k) != source for k in ('requested_url','source_identity','final_url')):
        return False
    old_urls, new_urls = (set(t['official_urls']) for t in (before, after))
    old_domains, new_domains = (set(t['domains']) for t in (before, after))
    if (not new_urls <= old_urls or not new_domains <= old_domains
            or (new_urls == old_urls and new_domains == old_domains)
            or receipt['source_url'] not in old_urls & new_urls
            or any(official_site(u, directories=review.directories) for u in old_urls - new_urls)
            or any(official_site('https://' + d, directories=review.directories) for d in old_domains - new_domains)):
        return False
    if (target_fingerprint(before, historical=True) != old.get('target_fingerprint')
            or target_fingerprint(after) != new.get('target_fingerprint')
            or canonical_requested_url(job['url']) != source
            or not any(live_claim(db, cid, scope) for cid, in db.execute(
                'SELECT claim_id FROM claims WHERE receipt_id=?', (rid,)))):
        return False
    previous, current = old['target_fingerprint'], new['target_fingerprint']
    if dict(old, target_fingerprint=current) != new:
        return False
    for obs in db.execute('''SELECT * FROM web_change_observations WHERE target_fingerprint=?
             AND source_identity=? AND content_hash=? AND processed!=2''',
             (previous, source, receipt['content_hash'])).fetchall():
        observation_links(db, obs, backfill=True)
    db.execute('INSERT OR IGNORE INTO binding_transitions VALUES (?,?,?,?,?,?)',
               (rid, scope, previous, current, POLICY_VERSION, _proof(db, receipt, scope)))
    if effective_auth(db, receipt, scope) != new:
        return False
    db.execute('''UPDATE web_change_baselines SET target_fingerprint=? WHERE target_fingerprint=? AND
        (source_observation_id IN (SELECT observation_id FROM web_change_evidence WHERE receipt_id=? AND scope=?)
         OR source_claim_id IN (SELECT claim_id FROM claims WHERE receipt_id=?))''',
        (current, previous, rid, scope, rid))
    return True


def live_claim(db, cid, scope='default'):
    from .store import validated_authorization
    from ..util.urls import registrable_domain
    row = db.execute("""SELECT r.*,s.parent_url,c.source_type,c.claim_id FROM claims c
        JOIN receipts r USING(receipt_id) JOIN web_receipt_scopes s USING(receipt_id)
        WHERE claim_id=? AND s.scope=? AND r.binding_current=1 AND s.binding_current=1
        AND c.venue_id=r.venue_id AND c.venue_key=r.venue_key AND c.content_hash=r.content_hash
        AND c.source_url=r.source_url AND c.source_type='own_site' AND c.verbatim_source=1
        AND c.evidence_origin='web_verbatim' AND c.evidence_role='page_span'
        AND r.source_kind='web' AND r.disposition IN ('applied','rules_only')
        AND s.parent_url IS NULL
        AND (c.extraction_method IS NOT 'rules' OR (SELECT disposition FROM claim_reconciliations
          WHERE claim_id=c.claim_id ORDER BY reconciliation_id DESC LIMIT 1)='model_confirmed')""",
        (cid, scope)).fetchone()
    if not row or not row['authorization_json'] or blocked(db, row, scope):
        return None
    auth = effective_auth(db, row, scope)
    if not auth or auth.get('requested_url') != row['requested_url'] or not row['final_url']:
        return None
    domain = registrable_domain(row['requested_url'])
    # Compare identities already admitted by record() including loopback fixtures.
    # Transport, target admission and publication each enforce their own scheme.
    return row if validated_authorization(row['source_url'], row['final_url'], auth, {domain}, testing=True) else None


def baseline_claim(db, cid):
    if not available(db):
        return None
    if db.execute('''SELECT 1 FROM claims c JOIN receipts r USING(receipt_id)
             JOIN web_change_observations o USING(venue_id,venue_key,content_hash)
             WHERE c.claim_id=? AND o.processed=2 AND o.requested_url=r.requested_url
             AND o.final_url=r.final_url AND NOT EXISTS
             (SELECT 1 FROM web_change_evidence e WHERE e.observation_id=o.observation_id)''', (cid,)).fetchone():
        return None
    if db.execute('''SELECT 1 FROM web_change_evidence e JOIN web_change_observations o USING(observation_id)
                      WHERE e.claim_id=? AND e.scope='default' AND o.processed=2''', (cid,)).fetchone():
        return None
    return live_claim(db, cid)


def projected(db, obs):
    """Read an observation through its proven transition, without rewriting history."""
    row = dict(obs)
    if available(db):
        for rid, current, proof in db.execute("""SELECT e.receipt_id,t.current_hash,t.proof_key
                FROM web_change_evidence e JOIN binding_transitions t USING(receipt_id,scope)
                WHERE e.observation_id=? AND e.scope='default' AND t.prior_hash=? AND t.policy_version=?""",
                (row['observation_id'], row['target_fingerprint'], POLICY_VERSION)):
            if proof == _proof(db, {'receipt_id': rid}, 'default'):
                row['target_fingerprint'] = current
                break
    return row


def observation_links(db, obs, *, backfill=False):
    """Legacy snapshots require a unique receipt and exact normalized value matches."""
    from .changes import normalized_claim
    from .normalize import stable_json
    from .store import read_claims, digest
    obs = projected(db, obs)
    oid = obs['observation_id']
    if not available(db) or revoked(db, 'observation', oid) or obs['processed'] == 2:
        return []
    links = list(db.execute('SELECT * FROM web_change_evidence WHERE observation_id=?', (oid,)))
    if not links and backfill:
        matches = db.execute("""SELECT r.* FROM receipts r JOIN web_receipt_scopes s USING(receipt_id)
            WHERE r.venue_id=? AND r.venue_key=? AND r.requested_url=? AND r.final_url=?
              AND r.content_hash=? AND s.scope='default' AND s.binding_current=1 AND r.binding_current=1""",
            tuple(obs[k] for k in ('venue_id','venue_key','requested_url','final_url','content_hash'))).fetchall()
        if len(matches) != 1 or blocked(db, matches[0]):
            return []
        receipt = matches[0]
        if (effective_auth(db, receipt) or {}).get('target_fingerprint') != obs['target_fingerprint']:
            return []
        candidates = read_claims(db, receipt_id=receipt['receipt_id'])
        values = []
        for item in json.loads(obs['values_json']):
            ids = [c['claim_id'] for c in candidates if normalized_claim(c) == item and live_claim(db, c['claim_id'])]
            if len(ids) != 1:
                return []
            values.append((oid, receipt['receipt_id'], ids[0], 'default', digest(stable_json(item)), POLICY_VERSION))
        if not values and not candidates:
            values.append((oid, receipt['receipt_id'], None, 'default', digest('[]'), POLICY_VERSION))
        db.executemany('INSERT OR IGNORE INTO web_change_evidence VALUES (?,?,?,?,?,?)', values)
        links = list(db.execute('SELECT * FROM web_change_evidence WHERE observation_id=?', (oid,)))
    if not links:
        return []
    values = {digest(stable_json(item)) for item in json.loads(obs['values_json'])}
    if (values or {digest('[]')}) != {r['value_key'] for r in links}:
        return []
    for link in links:
        if link['scope'] != 'default' or link['policy_version'] != POLICY_VERSION:
            return []
        if link['claim_id']:
            receipt = live_claim(db, link['claim_id'], link['scope'])
            claims = read_claims(db, receipt_id=link['receipt_id'], include_superseded=True)
            # Redacted review reasons carry no value. They may only hold an
            # existing field and cannot establish support for that field.
            redacted = {item['field'] for item in json.loads(obs['values_json'])
                        if item.get('reason') and 'value_json' not in item
                        and digest(stable_json(item)) == link['value_key']}
            if not any(c['claim_id'] == link['claim_id'] and (c['field'] in redacted or
                       digest(stable_json(normalized_claim(c))) == link['value_key']) for c in claims):
                return []
        else:
            receipt = db.execute('''SELECT r.*,s.parent_url FROM receipts r
                JOIN web_receipt_scopes s USING(receipt_id)
                WHERE r.receipt_id=? AND s.scope='default' AND r.binding_current=1
                AND s.binding_current=1 AND r.authorization_json IS NOT NULL''', (link['receipt_id'],)).fetchone()
            if values or not receipt or blocked(db, receipt):
                return []
        if (not receipt or receipt['receipt_id'] != link['receipt_id']
                or any(receipt[k] != obs[k] for k in ('venue_id','venue_key','requested_url','final_url','content_hash'))
                or obs['target_fingerprint'] != (effective_auth(db, receipt, link['scope']) or {}).get('target_fingerprint')):
            return []
    return links


def baseline_live(db, row):
    if row['source_claim_id']:
        receipt = baseline_claim(db, row['source_claim_id'])
        auth = receipt and effective_auth(db, receipt)
        return bool(auth and all(row[k] == receipt[k] for k in ('venue_id','venue_key'))
                    and all(row[k] == auth[k] for k in ('source_identity','target_fingerprint')))
    obs = db.execute("SELECT * FROM web_change_observations WHERE observation_id=?",
                     (row['source_observation_id'],)).fetchone()
    obs = projected(db, obs) if obs else None
    return bool(obs and obs['processed'] == 1 and all(row[k] == obs[k] for k in
                ('venue_id','venue_key','source_identity','target_fingerprint')) and observation_links(db, obs))


def event_live(db, event):
    if not available(db) or revoked(db, 'event', event['change_id']) or blocked(db, dict(event, source_type='own_site', binding_current=1)):
        return False
    if (event['event_kind'] == event['field'] and not (event['new_observation_id']
            and (event['predecessor_claim_id'] or event['predecessor_observation_id']))):
        return False
    if event['predecessor_claim_id'] and not live_claim(db, event['predecessor_claim_id']):
        return False
    for oid in (event['predecessor_observation_id'], event['new_observation_id']):
        if oid:
            obs = db.execute('SELECT * FROM web_change_observations WHERE observation_id=?', (oid,)).fetchone()
            if (not obs or obs['processed'] != 1 or any(obs[k] != event[k] for k in
                    ('venue_id', 'venue_key', 'source_identity')) or not observation_links(db, obs)):
                return False
            obs = projected(db, obs)
            if obs['target_fingerprint'] != event['target_fingerprint'] and not db.execute('''
                  SELECT 1 FROM web_change_evidence e JOIN binding_transitions t USING(receipt_id,scope)
                  WHERE observation_id=? AND prior_hash=? AND current_hash=? AND t.policy_version=?''',
                  (oid, event['target_fingerprint'], obs['target_fingerprint'], POLICY_VERSION)).fetchone():
                return False
    return True


def inventory_hold(db, oid):
    return bool(db.execute("""SELECT 1 FROM web_change_evidence e JOIN inventory_retirements i
           USING(receipt_id,scope) WHERE observation_id=?""", (oid,)).fetchone())


def retire_changes(db):
    """Preserve immutable events and invalidate every request containing a revoked one."""
    for obs in db.execute('SELECT * FROM web_change_observations WHERE processed!=2').fetchall():
        if not observation_links(db, obs, backfill=True) and not inventory_hold(db, obs['observation_id']):
            mark(db, 'observation', obs['observation_id'], 'evidence_hold')
            db.execute("UPDATE web_change_observations SET processed=2,diagnostic='evidence_hold' WHERE observation_id=?",
                       (obs['observation_id'],))
    for row in db.execute("SELECT rowid,* FROM web_change_baselines WHERE state='active'").fetchall():
        if not baseline_live(db, row):
            db.execute("UPDATE web_change_baselines SET state='needs_rebaseline' WHERE rowid=?", (row['rowid'],))
    for event in db.execute('SELECT * FROM web_change_events'):
        if not event_live(db, event) and not any(inventory_hold(db, oid) for oid in
                (event['new_observation_id'], event['predecessor_observation_id']) if oid):
            mark(db, 'event', event['change_id'], 'evidence_hold')
    db.execute("""INSERT OR IGNORE INTO publication_revocations
        SELECT request_id,generation_digest,change_id,?, 'evidence_hold' FROM publication_evidence
        JOIN source_revocations ON subject_kind='event' AND subject_key=change_id""", (POLICY_VERSION,))


def denied_bindings(db, scope):
    """An old success with a forbidden destination cannot authorize another retry."""
    return {tuple(row) for row in db.execute("""SELECT requested_url, venue_id, venue_key FROM receipts r
        JOIN source_revocations v ON v.subject_kind='receipt' AND v.subject_key=r.receipt_id
        WHERE scope IN ('*',?) AND reason_code!='shared_host'""", (scope,))}


def request_live(db, request, *, register=False):
    """Check every member, even for a generation created before the policy upgrade."""
    if db is None or not available(db):
        return False
    rid, generation = request['request_id'], request['generation_digest']
    if db.execute('SELECT 1 FROM publication_revocations WHERE request_id=? OR generation_digest=?',
                  (rid, generation)).fetchone():
        return False
    links = {r[0]: tuple(r[1:]) for r in db.execute(
        'SELECT change_id,generation_digest,policy_version FROM publication_evidence WHERE request_id=?', (rid,))}
    ids = request['change_ids']
    if links and links != dict.fromkeys(ids, (generation, POLICY_VERSION)):
        return False
    if register and not links:
        db.executemany('INSERT OR IGNORE INTO publication_evidence VALUES (?,?,?,?)',
                       ((rid, generation, cid, POLICY_VERSION) for cid in ids))
    invalid = []
    for cid in ids:
        event = db.execute('SELECT * FROM web_change_events WHERE change_id=?', (cid,)).fetchone()
        if not event or not event_live(db, event):
            invalid.append(cid)
    if invalid and register:
        db.executemany('INSERT OR IGNORE INTO publication_revocations VALUES (?,?,?,?,?)',
                       ((rid, generation, cid, POLICY_VERSION, 'evidence_hold') for cid in invalid))
    return bool(ids) and not invalid
