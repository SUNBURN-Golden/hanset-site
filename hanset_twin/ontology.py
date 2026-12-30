"""Ontology mapping and the temporal state machine (close old period, never overwrite)."""
import json
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from hanset_active.db import deterministic_id
from hanset_active.util.timeutil import kst_now
from hanset_active.util.urls import MULTI_LABEL_SUFFIXES, registrable_domain
from hanset_active.collect.shared_hosts import excluded_host
from hanset_active.venues import is_listing_title, is_listing_url
from .store import dumps, vhash

ENTITY_TYPES = ('venue', 'branch', 'facility', 'price_plan', 'hours', 'usage_condition', 'program')
FACILITY_KINDS = ('dry_sauna', 'wet_sauna', 'sauna', 'kiln_sauna', 'cold_plunge', 'rapid_cold_plunge',
                  'ice_bath', 'warm_bath', 'hot_bath', 'layout')
BATH_WORDS = {'건식': 'dry_sauna', '습식': 'wet_sauna', '스팀': 'wet_sauna', '한증막': 'kiln_sauna',
              '냉탕': 'cold_plunge', '아이스배스': 'ice_bath', '온탕': 'warm_bath', '열탕': 'hot_bath'}
# Sauna branches are expected to answer these slots; missing ones stay explicit 'unverified'.
REQUIRED_SLOTS = [
    ('facility', 'sauna', 'temperature_c'), ('facility', 'cold_plunge', 'temperature_c'),
    ('facility', 'rapid_cold_plunge', 'exists'), ('facility', 'warm_bath', 'exists'),
    ('facility', 'hot_bath', 'exists'), ('facility', 'dry_sauna', 'exists'), ('facility', 'wet_sauna', 'exists'),
    ('facility', 'cold_plunge', 'exists'), ('facility', 'layout', 'bath_list'),
    ('price_plan', 'day_pass', 'amount'), ('hours', 'regular', 'open_hours'), ('hours', 'closure', 'closure_rule'),
    ('usage_condition', 'foreigner', 'policy'), ('usage_condition', 'tattoo', 'policy'),
    ('usage_condition', 'age', 'min_age'), ('usage_condition', 'access', 'policy'), ('program', 'program', 'listing'),
]
RETENTION_DAYS = 365

def now_iso(clock=None):
    return kst_now(clock).isoformat()

def ensure_entity(db, entity_type, parent_id, kind, *, name=None, qualifiers=None, origin='active_store', clock=None):
    assert entity_type in ENTITY_TYPES
    q = qualifiers or {}
    eid = deterministic_id('entity', entity_type, parent_id, kind, q)
    db.execute('INSERT OR IGNORE INTO entities VALUES (?,?,?,?,?,?,?,?)',
               (eid, entity_type, parent_id, kind, name, dumps(q), now_iso(clock), origin))
    return eid

def add_alias(db, entity_id, alias, lang=None):
    from hanset_active.venues import normalize_name
    if alias and alias.strip():
        db.execute('INSERT OR IGNORE INTO aliases VALUES (?,?,?,?)', (entity_id, alias.strip(), branch_key(alias), lang))

def branch_key(name):
    """Normalisation that KEEPS branch tokens (지점/점/branch) so branches never collapse."""
    return re.sub(r'[^a-z0-9가-힣]', '', (name or '').casefold())

def brand_domain(website):
    """Offline ownership veto. A shared page may still support a source claim."""
    url = (website or '').strip()
    if not url or any(char in url for char in '\r\n\t'):
        return None
    if '://' not in url:
        url = 'https://' + url.removeprefix('//')
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in ('http', 'https') or parsed.username is not None
                or parsed.port == 0 or parsed.netloc.endswith(':') or not parsed.hostname or '\\' in parsed.netloc):
            return None
        host = parsed.hostname.encode('idna').decode().lower().removesuffix('.')
    except ValueError:
        return None
    # DNS suffixes are alphabetic or internationalized. IP literals have no owner domain.
    if '.' not in host or not re.fullmatch(r'[a-z]{2,63}|xn--[a-z0-9-]+', host.split('.')[-1]):
        return None
    domain = registrable_domain(host)
    from hanset_active.util.urls import is_collect_denied
    if is_collect_denied(url) or domain in MULTI_LABEL_SUFFIXES or is_listing_url(host) or excluded_host(host):
        return None
    return domain


def invalid_brand(kind):
    # Legacy name keys are branch_key() strings and cannot contain dots.
    key = kind.removeprefix('brand:')
    return '.' in key and brand_domain(key) is None


_SAUNA_NAME = re.compile(r'\b(?:sauna|spa)\b|사우나|스파', re.I)
_CROSSFIT = re.compile(r'crossfit|크로스\s*핏', re.I)
_HYROX_GYM = re.compile(
    r'(?:hyrox|하이록스).{0,40}(?:\bgym\b|\bbox\b|짐$|박스|체육관)'
    r'|(?:\bgym\b|\bbox\b|짐|박스|체육관)\s*(?:hyrox|하이록스)', re.I
)

_ARTICLE_TITLE = re.compile(
    r'\bWikipedia\s*$|추천|\bBEST\s*\d+\b|[?？](?:\s|$)|(?:\S+\s+){2}\S+[!！](?:\s|$)', re.I
)

def classify_branch(name, website=None, *, directory_name_confirmed=False):
    """Identify page titles and non-sauna businesses from branch metadata.

    Only unambiguous signals close evidence: an article/listicle title as the branch name, or an
    encyclopedia article as the branch website. A portal or directory website alone is NOT enough
    (real venues are often imported from directory listings), so it never closes claims here.
    CrossFit gyms are checked first so an affiliate listing never turns a gym into 'not_a_venue'."""
    name = name or ''
    # A sauna named first can mention nearby training facilities.
    sauna = _SAUNA_NAME.search(name)
    crossfit = _CROSSFIT.search(name)
    if crossfit and (not sauna or crossfit.start() < sauna.start()):
        return 'not_sauna'
    if _ARTICLE_TITLE.search(name) or is_listing_title(name) or is_listing_url(website):
        return 'not_a_venue'
    hyrox = _HYROX_GYM.search(name)
    if hyrox and (not sauna or hyrox.start() < sauna.start()):
        return 'not_sauna'
    if website:
        url = website.strip()
        try:
            parsed = urlsplit(url if '://' in url or url.startswith('//') else '//' + url)
            host = parsed.hostname
        except ValueError:
            host = None
        if host and registrable_domain(host) == 'wikipedia.org':
            return 'not_a_venue'
    return None

def subject_reason(row):
    return classify_branch(row['name'], row['website']) or classify_branch(row['name_ko'])


def excluded_branches(db):
    """Use originating metadata, never a merged subject to disqualify a curated branch."""
    for row in db.execute('''
        SELECT e.entity_id, e.name, c.name AS subject_name, c.website, c.name_ko, x.reason
        FROM entities e LEFT JOIN entity_exclusions x USING(entity_id)
        LEFT JOIN candidate_branches c ON c.subject_ref=(
            SELECT subject_ref FROM candidate_branches WHERE branch_id=e.entity_id
              AND (resolution IN ('csv_seed','new') OR resolution IS NULL)
            ORDER BY CASE resolution WHEN 'csv_seed' THEN 0 WHEN 'new' THEN 1 ELSE 2 END,
                     subject_ref LIMIT 1
        )
        WHERE e.entity_type='branch' AND (e.origin='active_store' OR x.entity_id IS NOT NULL)
        ORDER BY e.name, e.entity_id
    '''):
        reason = row['reason'] or subject_reason(row) or classify_branch(row['subject_name'])
        if reason:
            yield row['entity_id'], row['name'], reason


def map_field(field, value):
    """Evidence field -> list of (entity_type, kind, qualifiers, attribute, value, unit)."""
    out = []
    if field in ('name', 'address', 'website'):
        out.append(('branch', None, {}, field, value, None))
    elif field == 'hours' and isinstance(value, dict):
        if value.get('hours') == 'open_every_day':
            out.append(('hours', 'closure', {}, 'closure_rule', '연중무휴', None))
        else:
            q = {'scope': value.get('scope', 'unspecified')}
            if value.get('facility'): q['facility'] = value['facility']
            out.append(('hours', 'regular', q, 'open_hours', value.get('hours'), None))
    elif field == 'closures':
        out.append(('hours', 'closure', {}, 'closure_rule', value, None))
    elif field == 'price_day_pass' and isinstance(value, dict):
        q = {k: value[k] for k in ('ticket', 'scope', 'audience', 'duration_hours') if k in value}
        out.append(('price_plan', value.get('ticket', 'day_pass'), q, 'amount', value.get('amount'), 'KRW'))
    elif field == 'sauna_temp_c':
        out.append(('facility', 'sauna', {}, 'temperature_c', value, 'C'))
    elif field == 'cold_bath_temp_c':
        out.append(('facility', 'cold_plunge', {}, 'temperature_c', value, 'C'))
    elif field == 'rapid_cold_plunge':
        out.append(('facility', 'rapid_cold_plunge', {}, 'exists', bool(value), None))
    elif field in ('bath_composition', 'bath_layout', 'bath_presence') and isinstance(value, list):
        value = sorted({'습식' if word == '스팀' else word for word in value})
        if field != 'bath_presence':
            out.append(('facility', 'layout', {}, 'bath_list', value, None))
        if field != 'bath_layout':
            for word in value:
                if word in BATH_WORDS:
                    out.append(('facility', BATH_WORDS[word], {}, 'exists', True, None))
    elif field == 'foreigner_policy':
        out.append(('usage_condition', 'foreigner', {}, 'policy', value, None))
    elif field == 'tattoo_policy':
        out.append(('usage_condition', 'tattoo', {}, 'policy', value, None))
    elif field == 'min_age':
        out.append(('usage_condition', 'age', {}, 'min_age', value, None))
    elif field == 'access_policy':
        out.append(('usage_condition', 'access', {}, 'policy', value, None))
    return out

def subject_entity(db, branch_id, etype, kind, q, clock=None):
    return branch_id if etype == 'branch' else ensure_entity(db, etype, branch_id, kind, qualifiers=q, clock=clock)

def status_for(label, source_type):
    """Only an explicit rule match on the venue's own site is 'fact'. Directories and the
    curated CSV are 'source_claim'. Ambiguous matches never become values."""
    if label == 'fact' and source_type == 'own_site':
        return 'fact'
    if label in ('fact', 'source_claim'):
        return 'source_claim'
    return None

def _slot(entity_id, attribute, source_url):
    return deterministic_id('slot', entity_id, attribute, source_url or 'none')

def _bump(db, slot, at):
    latest = db.execute('SELECT max(effective_from) FROM facts WHERE slot_key=?', (slot,)).fetchone()[0]
    if latest and at <= latest:
        at = (datetime.fromisoformat(latest) + timedelta(microseconds=1)).isoformat()
    return at

def ensure_placeholder(db, entity_id, attribute, at, clock=None):
    """Explicit 'no evidence' fact so gaps are visible and never silently filled."""
    has_open = db.execute('SELECT 1 FROM facts WHERE entity_id=? AND attribute=? AND effective_to IS NULL', (entity_id, attribute)).fetchone()
    if has_open:
        return None
    slot = _slot(entity_id, attribute, None)
    at = _bump(db, slot, at)
    fid = deterministic_id('fact', slot, 'null', at)
    db.execute('''INSERT INTO facts(fact_id,entity_id,attribute,slot_key,value_json,value_hash,unit,status,source_url,source_type,
        evidence_locator,quote,origin_ref,collected_at,effective_from,rights,created_at)
        VALUES (?,?,?,?,NULL,?,NULL,'unverified',NULL,'none',?,NULL,'placeholder',?,?,'none',?)''',
        (fid, entity_id, attribute, slot, vhash(None), json.dumps({'reason': 'no_evidence'}), at, at, now_iso(clock)))
    return fid

def _snippet_evidence(locator, quote, status):
    return (locator.get('page_sha256'), locator.get('char_offsets'), quote, status)

def apply_snapshot(db, entity_id, attribute, source_url, values, *, at, clock=None, snippet_id=None, removed_at=None):
    """values: list of dicts(value, unit, status, source_type, locator, quote, origin_ref).
    One snapshot = everything one source document says about one slot at time `at`.
    Differences against the open period close the old facts and append new ones.
    A curated snippet work item has its own scope so its evidence can be withdrawn independently."""
    slot = _slot(entity_id, attribute, source_url)
    if snippet_id is not None:
        slot = deterministic_id('snippet_slot', slot, snippet_id)
    by_hash = {}
    for v in values:
        by_hash.setdefault(vhash(dumps(v['value'])), v)
    open_rows = {r['value_hash']: r for r in db.execute(
        'SELECT * FROM facts WHERE slot_key=? AND effective_to IS NULL', (slot,))}
    new_hashes = set(by_hash) - set(open_rows)
    gone = set(open_rows) - set(by_hash)
    revisions = {h for h in by_hash.keys() & open_rows.keys()
                 if snippet_id is not None
                 and _snippet_evidence(by_hash[h]['locator'], by_hash[h]['quote'], by_hash[h]['status'])
                 != _snippet_evidence(json.loads(open_rows[h]['evidence_locator']), open_rows[h]['quote'], open_rows[h]['status'])}
    def attribution(locator):
        validation = (locator or {}).get('validation') or {}
        return tuple(validation.get(k) for k in ('branch_key_hash', 'attribution_status', 'attribution_basis'))

    revisions.update(h for h in by_hash.keys() & open_rows.keys()
                     if any(by_hash[h][k] != open_rows[h][k] for k in ('source_type', 'status'))
                     or attribution(by_hash[h]['locator']) != attribution(json.loads(open_rows[h]['evidence_locator'])))
    new_hashes |= revisions
    gone |= revisions
    at = _bump(db, slot, at) if new_hashes else at
    created = []
    for h in sorted(new_hashes):
        v = by_hash[h]
        fid = deterministic_id('fact', slot, h, at)
        retention = (datetime.fromisoformat(at) + timedelta(days=RETENTION_DAYS)).isoformat()
        db.execute('''INSERT OR IGNORE INTO facts(fact_id,entity_id,attribute,slot_key,value_json,value_hash,unit,status,source_url,
            source_type,evidence_locator,quote,origin_ref,collected_at,effective_from,rights,retention_until,last_confirmed_at,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (fid, entity_id, attribute, slot, dumps(v['value']), h, v.get('unit'), v['status'], source_url, v['source_type'],
             dumps(v['locator']), (v.get('quote') or None) and v['quote'][:240], v['origin_ref'], v['collected_at'], at,
             'internal_review_only' if v['source_type'] == 'verified_csv' else 'public_page_factual',
             retention, at if snippet_id is None else v['collected_at'], now_iso(clock)))
        if source_url and source_url.startswith(('http://', 'https://')):
            from hanset_active.collect.source_metrics import count
            count('facts', source_url)
            if v['source_type'] == 'own_site' and v['status'] == 'fact':
                count('controls')
        created.append(fid)
    successor = created[0] if len(created) == 1 else None
    for h in gone:
        old = open_rows[h]
        reason = 'value_change' if by_hash and h not in revisions else 'evidence_removed'
        closed_at = max(at if created or removed_at is None else removed_at, old['effective_from'])
        db.execute('UPDATE facts SET effective_to=?, superseded_by=?, closed_reason=? WHERE fact_id=?',
                   (closed_at, successor, reason, old['fact_id']))
        for fid in created or [None]:
            db.execute('INSERT OR IGNORE INTO corrections VALUES (?,?,?,?,?,?,?)',
                       (deterministic_id('corr', old['fact_id'], fid), entity_id, attribute,
                        old['fact_id'], fid, reason, closed_at))
    for h in (by_hash.keys() & open_rows.keys()) - revisions:
        if snippet_id is None:
            db.execute('UPDATE facts SET last_confirmed_at=? WHERE fact_id=?', (at, open_rows[h]['fact_id']))
        else:
            v = by_hash[h]
            db.execute('UPDATE facts SET last_confirmed_at=?, evidence_locator=?, origin_ref=? WHERE fact_id=?',
                       (v['collected_at'], dumps(v['locator']), v['origin_ref'], open_rows[h]['fact_id']))
    if created:  # evidence arrived: close the unverified placeholder for this attribute
        for ph in db.execute("SELECT fact_id, effective_from FROM facts WHERE entity_id=? AND attribute=? AND status='unverified' AND effective_to IS NULL",
                             (entity_id, attribute)).fetchall():
            db.execute("UPDATE facts SET effective_to=?, superseded_by=?, closed_reason='evidence_found' WHERE fact_id=?",
                       (max(at, ph[1]), created[0], ph[0]))
            db.execute('INSERT OR IGNORE INTO corrections VALUES (?,?,?,?,?,?,?)',
                       (deterministic_id('corr', ph[0], created[0]), entity_id, attribute, ph[0], created[0], 'evidence_found', at))
    return created

def refresh_conflicts(db, clock=None):
    """Keep conflicting open values side by side; never pick a winner automatically."""
    at = now_iso(clock)
    seen = set()
    rows = db.execute('''SELECT entity_id, attribute, json_group_array(fact_id) ids, count(DISTINCT value_hash) n,
        count(DISTINCT source_url) sources FROM facts WHERE effective_to IS NULL AND value_json IS NOT NULL
        GROUP BY entity_id, attribute HAVING n>1''').fetchall()
    for r in rows:
        ids = sorted(json.loads(r['ids']))
        if r['attribute'] == 'bath_list':
            values = [json.loads(db.execute('SELECT value_json FROM facts WHERE fact_id=?', (fid,)).fetchone()[0]) for fid in ids]
            if len({dumps(sorted({'습식' if w == '스팀' else w for w in v})) for v in values}) == 1:
                continue
        cid = deterministic_id('conflict', r['entity_id'], r['attribute'], ids)
        seen.add(cid)
        reason = 'same_source_multiple_values' if r['sources'] == 1 else 'sources_disagree'
        db.execute('INSERT OR IGNORE INTO conflicts VALUES (?,?,?,?,?,?,?,?)',
                   (cid, r['entity_id'], r['attribute'], json.dumps(ids), reason, 'open', at, at))
        if reason == 'same_source_multiple_values':
            db.execute('''INSERT INTO review_queue VALUES (?,?,?,?,?,?)
                ON CONFLICT(review_id) DO UPDATE SET state='open', details=excluded.details''',
                (deterministic_id('rq', cid), reason, cid, dumps({'fact_ids': ids}), 'open', at))
    for (cid,) in db.execute("SELECT conflict_id FROM conflicts WHERE state='open'").fetchall():
        if cid not in seen:
            db.execute("UPDATE review_queue SET state='resolved' WHERE ref=? AND kind='same_source_multiple_values'", (cid,))
            db.execute("UPDATE conflicts SET state='obsolete', updated_at=? WHERE conflict_id=?", (at, cid))
    return len(seen)
