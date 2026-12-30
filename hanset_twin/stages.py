"""Nine daemon stages. Each is resumable from its checkpoint and processes items in seq order."""
import csv
import hashlib
import json
import re
import sqlite3
from hanset_active import source_revocations as decisions
from hanset_active.util.source_policy import FOREIGN_CITY, POLICY_VERSION, collection_denial
from hanset_active.util.documents import classify
from collections import Counter, defaultdict
from functools import cached_property
from pathlib import Path
from posixpath import normpath
from urllib.parse import unquote, urlsplit
from hanset_active.collect.config import official_site
from hanset_active.collect.promotion_policy import domain_host
from hanset_active.collect.shared_hosts import excluded_host
from hanset_active.config import load_profile
from hanset_active.crawl_policy import is_korean_news, is_naver
from hanset_active.extract import html as html_rules
from hanset_active.db import deterministic_id
from hanset_active.discover.candidates import public_url
from hanset_active.extract import fields as field_rules
from hanset_active.util.pii import strip_pii
from hanset_active.util.urls import is_collect_denied, is_denied, registrable_domain, canonicalize
from hanset_active.extract.validation import (ACTIVE_VALIDATION_VERSION, _roundup_section,
                                              page_verdict, portals as _portals, stored_validation)

from . import ontology as onto
from . import prices
from . import snippets as snippet_input
from .store import dumps


def _own_site(url):
    if url and official_site(url) and registrable_domain(url) not in _portals():
        return url
    return ''

CSV_COLUMNS_TEXT = ('notable', 'notes', 'price_note')
SUPPORTED_NOTE = {
    'instagram.com': 'Required source, NOT collected: login wall and no approved Graph API token. No account rotation, impersonation or proxies.',
    'naver.com': 'Automated collection prohibited.',
    'catchtable.co.kr': 'Booking platform. Venue information is third-party evidence.',
}

class Ctx:
    def __init__(self, db, active, *, csv_path, run_id, snippets_path=snippet_input.DEFAULT_SNIPPETS, clock=None, batch=500):
        self.db, self.active, self.csv_path, self.run_id, self.clock, self.batch = db, active, Path(csv_path), run_id, clock, batch
        self.snippets_path = Path(snippets_path)
        self._active_docs = {}

    @cached_property
    def directories(self):
        if self.active is None:
            return frozenset()
        from hanset_active.discover import listings
        try:
            return listings.snapshot(self.active)
        except (sqlite3.Error, ValueError, TypeError, RecursionError):
            return None

    @cached_property
    def snippets(self):
        return snippet_input.load(self.snippets_path)

def _seq(db):
    return (db.execute('SELECT max(seq) FROM work_items').fetchone()[0] or 0) + 1

# 1. discover ---------------------------------------------------------------
def discover(ctx, cursor):
    """Register sources with rights/coverage, and candidate branches from both origins."""
    db, at = ctx.db, onto.now_iso(ctx.clock)
    n = 0
    structured = getattr(ctx, 'structured_only', False)
    if ctx.active is not None:
        for s in ctx.active.execute('SELECT domain, url, state, source_type, reason FROM sources'):
            supported = int(s['state'] in ('registered', 'deprioritized') and not decisions.denied(ctx.active, 'https://' + s['domain'], s['url']))
            kind = s['source_type']
            if kind in ('own_site', 'official_directory') and (not supported or ctx.directories is None
                    or kind == 'official_directory' or not official_site('https://' + s['domain'], directories=ctx.directories)):
                kind = 'third_party'
            db.execute('INSERT OR REPLACE INTO source_rights VALUES (?,?,?,?,?,?,?,?,?)',
                (s['domain'], kind, json.dumps(['name', 'address', 'website', 'hours', 'closures', 'price_day_pass',
                 'bath_composition', 'sauna_temp_c', 'cold_bath_temp_c', 'rapid_cold_plunge', 'foreigner_policy', 'tattoo_policy']),
                 'public_page_factual', 7, ('facts and validation metadata' if getattr(ctx, 'structured_only', False)
                                          else 'facts: keep history; quotes: 365 days; raw HTML stays in active store'), supported,
                 None if supported else f"state={s['state']}", at))
        n += _discover_active_branches(ctx, at)
    for domain, note in SUPPORTED_NOTE.items():
        if structured and domain == 'catchtable.co.kr':
            continue
        db.execute('INSERT OR REPLACE INTO source_rights VALUES (?,?,?,?,?,?,?,?,?)',
                   (domain, 'sns' if 'instagram' in domain else 'third_party', '[]', 'none', None, 'not stored', 0, note, at))
    return cursor, n + _discover_csv_branches(db, _csv_branches(_load_csv_rows(ctx)), at)

def _discover_active_branches(ctx, at, *, existing_only=False):
    """Recheck changed active metadata even when the subject already has a branch."""
    n = 0
    for row in ctx.active.execute('SELECT venue_key, name, name_ko, website, city FROM venues'):
        if _owner_excluded(row['name'], row['name_ko'], row['website']):
            continue
        ref = 'active:' + row['venue_key']
        if not existing_only and not _foreign(row):
            ctx.db.execute('''INSERT OR IGNORE INTO candidate_branches
                (subject_ref,name,name_ko,website,city,origin,updated_at) VALUES (?,?,?,?,?,'active_store',?)''',
                (ref, row['name'], row['name_ko'], row['website'], row['city'], at))
        if not existing_only or onto.subject_reason(row) or _foreign(row):
            ctx.db.execute("""UPDATE candidate_branches SET name=?, name_ko=?, website=?, city=?, updated_at=?
                WHERE subject_ref=? AND origin='active_store'
                  AND coalesce(resolution,'') NOT IN ('not_a_venue','not_sauna')""",
                (row['name'], row['name_ko'], row['website'], row['city'], at, ref))
        n += 1
    return n


def _csv_branches(rows):
    branches = {}
    for _, row in rows.values():
        if not _excluded(row):
            branches.setdefault(row['name'], row)
    return branches

def _snippet_hostname(url):
    return (urlsplit(url).hostname or '').lower().rstrip('.').removeprefix('www.')

def _snippet_path(url):
    return normpath('/' + unquote(urlsplit(url).path).lstrip('/')).rstrip('/')

_BRANCH_HOME = re.compile(r'(?:en|ko|ja|zh)(?:[-_][a-z]{2,4})?|(?:index|home|main)\.(?:html?|php|aspx?)', re.I)

def _branch_path(website):
    path = _snippet_path(website)
    while _BRANCH_HOME.fullmatch(path.rpartition('/')[2]):
        path = path.rpartition('/')[0]
    return path

def _snippet_branches(ctx):
    csv_matches, active_matches = defaultdict(list), defaultdict(list)
    owners = defaultdict(set)
    profile = load_profile()

    def register_website(name, website):
        if (website and _own_site(website) and official_site(website, profile=profile)
                and not excluded_host(_snippet_hostname(website), profile=profile)):
            owners[_snippet_hostname(website)].add((_branch_path(website), name))

    for _, row in _read_csv_rows(ctx.csv_path):
        name, website = row['name'], public_url(row.get('website'))
        csv_matches[name].append(None if _excluded(row) else ('csv:' + name, website))
        register_website(name, website)
    active_branches = (ctx.active.execute("SELECT 'active:' || venue_key AS subject_ref, name, name_ko, website FROM venues")
                       if ctx.active is not None else ctx.db.execute("SELECT subject_ref, name, name_ko, website FROM candidate_branches WHERE origin='active_store'"))
    for row in active_branches:
        name, website = row['name'], public_url(row['website'])
        if _owner_excluded(name, row['name_ko'], row['website']):
            continue
        active_matches[name].append((row['subject_ref'], website))
        register_website(name, website)
    ambiguous = {name for matches in (csv_matches, active_matches) for name, rows in matches.items() if len(rows) > 1}
    for name in (csv_matches.keys() & active_matches.keys()) - ambiguous:
        csv_branch, active_branch = csv_matches[name][0], active_matches[name][0]
        websites = [branch[1] for branch in (csv_branch, active_branch) if branch and branch[1]]
        if len({(_snippet_hostname(url), _snippet_path(url), urlsplit(url).query) for url in websites}) > 1:
            ambiguous.add(name)
    branches = {name: rows[0] for name, rows in (active_matches | csv_matches).items() if name not in ambiguous}
    return branches, ambiguous, owners

def _snippet_source(url, branch, website, owners):
    host, path = _snippet_hostname(url or ''), _snippet_path(url or '')
    matches = [(len(prefix), name) for prefix, name in owners.get(host, ())
               if path == prefix or path.startswith(prefix + '/')]
    if matches:
        deepest = max(length for length, _ in matches)
        names = {name for length, name in matches if length == deepest}
        if len(names) == 1 and branch not in names:
            return 'third_party', 'other_branch_page'
        if names == {branch} and website and host == _snippet_hostname(website):
            return 'own_site', None
    return 'third_party', None

def _discover_csv_branches(db, branches, at):
    for row in branches.values():
        db.execute('INSERT OR IGNORE INTO candidate_branches(subject_ref,name,name_ko,website,city,origin,updated_at) VALUES (?,?,?,?,?,?,?)',
                   ('csv:' + row['name'], row['name'], row.get('name_ko'), row.get('website'), row.get('city'), 'verified_csv', at))
    return len(branches)

def _excluded(row):
    return ('excluded' in (row.get('verification_status') or '').lower()
            or _owner_excluded(row.get('name'), row.get('name_ko'), row.get('website')))

# The owner excluded this venue (declined publication): it must never become a branch,
# whatever the verification_status column says.
_OWNER_EXCLUDED = re.compile(r'runport|런포트|butfit', re.I)

def _owner_excluded(*fields):
    return any(_OWNER_EXCLUDED.search(f or '') for f in fields)

# 2. incremental fetch ------------------------------------------------------
def incremental_fetch(ctx, cursor):
    """No network here: the active bot (hanset_active cron) does polite fetching. This stage pulls
    new raw documents from that store after the cursor, plus curated CSV rows and snippets."""
    db, at, n = ctx.db, onto.now_iso(ctx.clock), 0
    cur = json.loads(cursor) if cursor else {'fetched_at': ''}
    if ctx.active is not None:
        structured = getattr(ctx, 'structured_only', False)
        if structured and not ctx.active.execute(
            "SELECT 1 FROM sqlite_master WHERE name='active_evidence_ready'").fetchone():
            # The older store has no scheduled evidence to ingest.
            rows = []
        elif structured:
            rows = ctx.active.execute('''SELECT DISTINCT d.raw_id, d.canonical_url, d.url, d.parent_url, d.fetched_at,
                       d.content_hash, coalesce(r.recorded_at,d.fetched_at) AS visible_at
                FROM raw_documents d JOIN observations o ON o.raw_id=d.raw_id
                JOIN active_evidence_ready r ON r.raw_id=d.raw_id
                WHERE d.outcome='ok'
                  AND (coalesce(r.recorded_at,d.fetched_at),d.raw_id)>(?,?)
                ORDER BY visible_at,d.raw_id''',
                (cur.get('visible_at', cur['fetched_at']), cur.get('raw_id', ''))).fetchall()
        else:
            rows = ctx.active.execute('''SELECT DISTINCT d.raw_id, d.canonical_url, d.url, d.parent_url, d.fetched_at,
                       d.content_hash, d.fetched_at AS visible_at FROM raw_documents d
                JOIN observations o ON o.raw_id=d.raw_id WHERE d.outcome='ok' AND (d.fetched_at,d.raw_id)>(?,?)
                ORDER BY d.fetched_at, d.raw_id''', (cur['fetched_at'],cur.get('raw_id',''))).fetchall()
        for r in rows:
            cur.update(fetched_at=r['fetched_at'], visible_at=r['visible_at'], raw_id=r['raw_id'])
            if decisions.denied(ctx.active, r['url'], r['canonical_url'], r['parent_url']):
                continue
            db.execute('INSERT OR IGNORE INTO work_items VALUES (?,?,?,?,?,?,NULL,?,?)',
                       (r['raw_id'], 'active_store', r['canonical_url'], r['url'] or r['canonical_url'], r['fetched_at'], r['content_hash'], _seq(db), at))
            n += 1
    for item, (_, row) in _load_csv_rows(ctx).items():
        if _excluded(row) or db.execute('SELECT 1 FROM work_items WHERE item_id=?', (item,)).fetchone():
            continue
        fetched = (row.get('last_verified') or at[:10])[:10] + 'T00:00:00+09:00'
        db.execute('INSERT INTO work_items VALUES (?,?,?,?,?,?,NULL,?,?)',
                   (item, 'verified_csv', 'csv:saunas.csv#' + row['name'], row.get('source_url') or None,
                    fetched, item.removeprefix('csv:'), _seq(db), at))
        n += 1
    n += _register_snippets(db, ctx.snippets, at)
    return json.dumps(cur), n

def _register_snippets(db, snippets, at):
    n = 0
    for item_id, item in snippets.items():
        if db.execute('SELECT 1 FROM work_items WHERE item_id=?', (item_id,)).fetchone():
            continue
        db.execute('INSERT INTO work_items VALUES (?,?,?,?,?,?,NULL,?,?)',
                   (item_id, 'official_snippet', item.canonical_url, item.source_url,
                    item.fetched_at or at, item.content_hash, _seq(db), at))
        n += 1
    return n

# 3. change detect ----------------------------------------------------------
def change_detect(ctx, cursor):
    db, n = ctx.db, 0
    for w in db.execute('SELECT * FROM work_items WHERE seq>? ORDER BY seq LIMIT ?', (int(cursor or 0), ctx.batch)).fetchall():
        prev = db.execute('SELECT content_hash FROM work_items WHERE canonical_url=? AND seq<? ORDER BY seq DESC LIMIT 1', (w['canonical_url'], w['seq'])).fetchone()
        db.execute('UPDATE work_items SET changed=? WHERE item_id=?', (int(prev is None or prev[0] != w['content_hash']), w['item_id']))
        cursor = w['seq']; n += 1
    return str(cursor or 0), n

# 4. extract ----------------------------------------------------------------
_AGE = re.compile(r'(?:age|ages)\s*(\d{1,2})\s*\+|(\d{1,2})\s*세\s*이상')
def _access(type_text):
    t = (type_text or '').lower()
    if 'open to non-guests' in t: return 'open_to_non_guests'
    if 'guests only' in t or '(guests)' in t: return 'guests_only'
    if 'members' in t: return 'members_and_guests'
    if 'reservation' in t or 'booking only' in t: return 'reservation_required'
    return None

# Deterministic price_note classifier. A curated price_krw becomes 'day_pass' only when the
# amount itself appears in the note next to a general/adult single-admission cue; hotel-guest
# rates/add-ons become 'guest_rate'; spa courses, treatments and memberships stay 'listed_price'.
_ADMIT_CUE = re.compile(r'정상가|일반|대인|성인|adults?|종일권|일일|입장료|입장권|1회\s*이용권|1회권|day.?pass|admission|single\s*entry|\bentry\b|\b1\s*person\b|1인|day\s*\(', re.I)
_GUEST_CUE = re.compile(r'투숙객|숙박객|게스트|guests?[-\s]only|guest\s*rate|add-?on|애드온', re.I)
_COURSE_CUE = re.compile(r'시수|체험권|코스|\bcourse\b|treatment|membership|멤버십|회원권|패키지|package|프로그램|세신', re.I)
_GUESTS_ONLY_NOTE = re.compile(r'guests?[-\s]only|투숙객\s*전용|숙박객\s*전용|게스트\s*전용', re.I)

def classify_price_note(note, amount_krw):
    """Classify the curated CSV price from its note. Deterministic string rules only.
    Returns (ticket, qualifiers): ticket in {'day_pass','guest_rate','listed_price'};
    qualifiers (day_pass only) may carry scope/audience/duration_hours."""
    note = (note or '').strip()
    try:
        amount = int(str(amount_krw).strip())
    except (TypeError, ValueError):
        return 'listed_price', {}
    if not note or amount <= 0 or field_rules._UNCONFIRMED.search(note):
        return 'listed_price', {}
    matches = [text for _, n, text in prices.contexts(note, bare=True) if n == amount]
    if matches and (_GUESTS_ONLY_NOTE.search(note) or any(_GUEST_CUE.search(t) for t in matches)):
        return 'guest_rate', {}
    if len(matches) == 1:
        text = matches[0]
        if not _COURSE_CUE.search(text):
            decision = prices.classify_context({}, text)
            admission = _ADMIT_CUE.search(text) or prices.ENTRY.search(text)
            if not admission and decision.value.get('audience') == 'child':
                # A plain child tariff may share an explicit adult admission heading.
                admission = prices.classify_day_pass({'amount': amount}, note).clear_tier
            if admission and not decision.reason:
                return 'day_pass', decision.value
    return 'listed_price', {}

def _read_csv_rows(path):
    if path.exists():
        with path.open(encoding='utf-8-sig') as stream:
            yield from enumerate(csv.DictReader(stream), 2)

def _load_csv_rows(ctx):
    return {'csv:' + hashlib.sha256(json.dumps(row, ensure_ascii=False, sort_keys=True).encode()).hexdigest(): (line, row)
            for line, row in _read_csv_rows(ctx.csv_path)}

def _add_candidate(db, w, subject, field, value, unit, label, stype, url, quote, locator, ref, at):
    candidate_id = deterministic_id('cand', w['item_id'], ref, field, value)
    db.execute('INSERT OR IGNORE INTO candidates(cand_id,item_id,seq,subject_ref,field,value_json,unit,label,source_type,source_url,quote,locator,origin_ref,observed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (candidate_id, w['item_id'], w['seq'], subject, field, dumps(value), unit, label, stype, url, quote, dumps(locator), ref, at))
    return candidate_id

def _age_matches(text):
    if not field_rules._UNCONFIRMED.search(text):
        for m in _AGE.finditer(text):
            yield int(m[1] or m[2]), text[max(0, m.start()-40):m.end()+40][:240], {'char_offsets': [m.start(), m.end()]}

def _extract_csv_item(db, w, line, row):
    """Deterministic extraction of one curated CSV row: website, classified price, access from
    the type column, and the shared field rules over every text column (PII stripped)."""
    if _excluded(row):
        return
    subject, url, at = 'csv:' + row['name'], row.get('source_url') or row.get('website'), w['fetched_at']
    base = {'file': 'saunas.csv', 'line': line}
    def add(field, value, unit, label, quote, locator, ref):
        _add_candidate(db, w, subject, field, value, unit, label, 'verified_csv', url, quote, locator, ref, at)
    if row.get('website'):
        add('website', row['website'], None, 'fact', row['website'][:240], {**base, 'column': 'website'}, f'csv:{line}:website')
    if (row.get('price_krw') or '').strip().isdigit() and not field_rules._UNCONFIRMED.search(row.get('price_note') or ''):
        note = strip_pii(row.get('price_note') or '')
        amount = int(row['price_krw'])
        ticket, quals = classify_price_note(note, amount)
        value = {'amount': amount, 'ticket': ticket, 'scope': 'unspecified', **quals}
        # Check the full note before shortening the stored evidence.
        repeated = sum(n == amount for _, n, _ in prices.contexts(note, bare=True)) > 1
        label = 'unverified' if repeated or prices.classify_day_pass(value, note).ambiguous else 'fact'
        add('price_day_pass', value, 'KRW', label,
            note[:240], {**base, 'column': 'price_krw'}, f'csv:{line}:price')
    acc = _access(row.get('type'))
    if acc:
        add('access_policy', acc, None, 'fact', strip_pii(row['type'])[:240], {**base, 'column': 'type'}, f'csv:{line}:type')
    for col in CSV_COLUMNS_TEXT:
        text = strip_pii(row.get(col) or '')
        for r in field_rules.extract(text):
            if r['field'] == 'price_day_pass':
                continue  # CSV prices come only from the curated price_krw + classifier above
            add(r['field'], r['value'], r.get('unit'), 'unverified' if r['ambiguous'] else 'fact', r['quote'],
                {**base, 'column': col, **r['locator']}, f"csv:{line}:{col}:{r['rule_id']}:{r['locator']}")
        for age, quote, locator in _age_matches(text):
            add('min_age', age, 'years', 'fact', quote, {**base, 'column': col, **locator},
                f"csv:{line}:{col}:age:{locator['char_offsets'][0]}")

def _snippet_matches(text, *, official=False):
    seen = []
    for match in field_rules.extract(text):
        if match['field'] != 'price_day_pass':
            yield match
            continue
        seen.append(match['locator']['char_offsets'])
        if match['value']['ticket'] != 'day_pass':
            yield match
            continue
        # The collector assigns sentence-wide qualifiers. Rebuild them locally
        # from the original snippet before grouping equal values.
        value = {'ticket': 'day_pass', 'amount': match['value']['amount'], 'scope': 'unspecified'}
        if 'facility' in match['value']:
            value['facility'] = match['value']['facility']
        yield {**match, 'value': value, 'quote': text}
    if official and prices.ENTRY.search(text) and not field_rules._UNCONFIRMED.search(text):
        for m, amount, context in prices.contexts(text):
            if any(a < m.end() and b > m.start() for a, b in seen):
                continue
            if not prices.classify_context({}, context).reason and (
                    not prices.ENTRY.search(context) or _COURSE_CUE.search(context)
                    or _GUEST_CUE.search(context) or field_rules.RESTRICTION_CUE.search(context)):
                continue
            yield dict(field='price_day_pass', unit='KRW', quote=text, ambiguous=False,
                       value={'ticket': 'day_pass', 'scope': 'unspecified', 'amount': amount},
                       locator={'char_offsets': list(m.span())}, rule_id='price_day_pass.explicit.v1')
    for age, quote, locator in _age_matches(text):
        yield dict(field='min_age', value=age, unit='years', quote=quote, locator=locator,
                   rule_id='age', ambiguous=False)

def _extract_snippet_item(ctx, w, item, branch_index):
    db = ctx.db
    branches, ambiguous, owners = branch_index
    branch = branches.get(item.branch)
    subject, website = branch if branch else ('csv:' + strip_pii(item.branch), None)
    url = item.source_url
    at = item.fetched_at or w['fetched_at']
    db.execute('UPDATE work_items SET canonical_url=?, source_url=?, fetched_at=?, content_hash=? WHERE item_id=?',
               (item.canonical_url, url, at, item.content_hash, w['item_id']))
    source_type, source_rejection = _snippet_source(url, item.branch, website, owners)

    def add(match, locator, observed, evidence):
        label = 'unverified' if match['ambiguous'] else 'fact'
        ref = w['item_id'] + ':' + deterministic_id(match['rule_id'], evidence)
        _add_candidate(db, w, subject, match['field'], match['value'], match['unit'], label, source_type,
                       url, match['quote'], locator, ref, observed)

    official = source_type == 'own_site' and not _excluded_review_source(url)
    tiers = defaultdict(set)
    matches = {}
    baths = {False: [], True: []}
    for snippet in item.snippets:
        base = {'file': ctx.snippets_path.name, 'line': snippet.line,
                'page_sha256': snippet.page_sha256, 'checked_at': snippet.checked_at}
        observed = snippet.fetched_at or at
        reason = snippet.rejection
        if reason is None and branch is None:
            reason = 'ambiguous_branch' if item.branch in ambiguous else 'unknown_branch'
        reason = reason or source_rejection
        if reason:
            ref = w['item_id'] + ':' + deterministic_id(base)
            candidate_id = _add_candidate(db, w, subject, 'snippet', None, None, 'unverified',
                                          'third_party', snippet.source_url, None, base, ref, observed)
            db.execute("UPDATE candidates SET verdict='rejected', verdict_reason=? WHERE cand_id=?",
                       (reason, candidate_id))
            continue
        quote = snippet.quote
        for match in _snippet_matches(quote, official=official):
            if match['field'] == 'price_day_pass' and match['value']['ticket'] == 'day_pass':
                decision = prices.classify_day_pass(match['value'], quote)
                match['value'] = decision.value
                match['ambiguous'] = decision.ambiguous or (match['ambiguous'] and not (official and decision.clear_tier))
                match['reason'] = decision.reason
                if not decision.reason:
                    tier = tuple(decision.value.get(k) for k in ('scope', 'audience', 'duration_hours'))
                    tiers[tier].add(decision.value['amount'])
                    match['tier'] = tier
            locator = {**base, **match['locator']}
            if match['field'] == 'bath_composition':
                baths[match['ambiguous']].append(({**match, 'quote': quote}, locator, observed))
                continue
            key = (match['field'], dumps(match['value']), match.get('reason'))
            previous = matches.get(key)
            if previous is None or (not match['ambiguous'], observed) > (not previous[0]['ambiguous'], previous[2]):
                matches[key] = (match, locator, observed)

    for match, locator, observed in matches.values():
        if 'tier' in match and len(tiers[match['tier']]) > 1:
            match['ambiguous'] = True
        add(match, locator, observed, locator)
    # Keep ambiguous bath matches out of the verified union.
    if bath_matches := baths[False] or baths[True]:
        first, locator, _ = bath_matches[0]
        value = sorted({word for match, _, _ in bath_matches for word in match['value']})
        locators = [loc for _, loc, _ in bath_matches]
        lines = sorted({loc['line'] for loc in locators})
        add({**first, 'value': value}, {**locator, 'lines': lines},
            max(observed for _, _, observed in bath_matches), locators)
        for match, locator, observed in bath_matches:
            add({**match, 'field': 'bath_presence'}, locator, observed, locator)

def _active_obs_verdict(ctx, obs, raw, venue):
    if raw is None:
        return 'raw_unavailable'
    url = raw['canonical_url'] or raw['url'] or ''
    cache = ctx._active_docs
    if raw['raw_id'] not in cache:
        try:
            cache[raw['raw_id']] = html_rules.extract(Path(raw['blob_path']).read_bytes(), url)
        except (OSError, TypeError):
            cache[raw['raw_id']] = None
    if cache[raw['raw_id']]:
        reason = classify(cache[raw['raw_id']], url)['reason']
        if reason and reason not in ('framework_asset', 'static_asset'):
            return reason
    return page_verdict(obs, cache[raw['raw_id']], url, raw['content_type'], venue, portal_domains=_portals())


def _validation_metadata(locator):
    try:
        data = json.loads(locator or '{}')
        saved = data.get('validation') if isinstance(data, dict) else None
        if (isinstance(saved, dict) and saved.get('version') in (1, ACTIVE_VALIDATION_VERSION)
                and 'reason' in saved and re.fullmatch(r'[0-9a-f]{64}', saved.get('evidence_hash', ''))):
            return saved
    except (TypeError, ValueError):
        pass
    return None


def _has_validated_evidence(locator):
    validation = _validation_metadata(locator)
    return validation is not None and validation['reason'] is None


def _stored_validation(ctx, observation):
    return stored_validation(ctx.active, observation) or {'reason': 'validation_missing', 'section': None}


def _held(db, origin_ref):
    return db.execute('SELECT 1 FROM source_holds WHERE origin_ref=?', (origin_ref,)).fetchone() is not None


def _extract_structured_item(ctx, w, observations):
    groups = {}
    for obs in observations:
        validation = _stored_validation(ctx, obs)
        if obs['field'] == 'bath_composition' and not validation['reason']:
            groups.setdefault((obs['venue_key'], validation['section']), set()).update(json.loads(obs['value_json']))
    for obs in observations:
        validation = _stored_validation(ctx, obs)
        field, value = obs['field'], json.loads(obs['value_json'] or 'null')
        if field == 'bath_composition':
            value = sorted(groups.get((obs['venue_key'], validation['section']), value or []))
        if field == 'hours' and isinstance(value, dict) and value.get('hours') == 'open_every_day':
            field, value = 'closures', '연중무휴'
        locator = {'validation': validation}
        cid = _add_candidate(ctx.db, w, 'active:' + obs['venue_key'], field, value, obs['unit'],
                       obs['label_status'], obs['source_type'], obs['source_url'], None, locator,
                       obs['obs_id'], w['fetched_at'])
        if validation['reason']:
            ctx.db.execute("UPDATE candidates SET verdict='rejected', verdict_reason=? WHERE cand_id=?",
                           (validation['reason'], cid))
            if validation['reason'] == 'validation_missing':
                ctx.db.execute('INSERT OR IGNORE INTO review_queue VALUES (?,?,?,?,?,?)',
                               (deterministic_id('rq', cid, 'validation_missing'), 'active_validation',
                                cid, '{}', 'open', onto.now_iso(ctx.clock)))


def _extract_active_item(ctx, w):
    raw = ctx.active.execute('SELECT * FROM raw_documents WHERE raw_id=?', (w['item_id'],)).fetchone()
    if raw and decisions.denied(ctx.active, raw['url'], raw['canonical_url'], raw['parent_url']):
        return
    observations = []
    for item in ctx.active.execute('SELECT * FROM observations WHERE raw_id=?', (w['item_id'],)):
        o = dict(item)
        url = o['source_url']
        if _held(ctx.db, o['obs_id']) or decisions.denied(ctx.active, url):
            continue
        if o['source_type'] in ('own_site', 'official_directory') and (
                ctx.directories is None or not official_site(url, directories=ctx.directories)
                or o['source_type'] == 'official_directory'):
            o.update(source_type='third_party', label_status='source_claim')
        observations.append(o)
    if getattr(ctx, 'structured_only', False) or (raw is not None and not raw['blob_path']):
        _extract_structured_item(ctx, w, observations)
        return
    bath_groups = {}
    for o in observations:
        venue = ctx.active.execute('SELECT * FROM venues WHERE venue_key=?', (o['venue_key'],)).fetchone()
        if o['field'] != 'bath_composition' or _active_obs_verdict(ctx, o, raw, venue):
            continue
        doc = ctx._active_docs.get(raw['raw_id'])
        if doc is None:
            continue
        section = _roundup_section(doc, raw['canonical_url'] or raw['url'], o['quote'] or '')
        key = (o['venue_key'], section)
        bath_groups.setdefault(key, set()).update(json.loads(o['value_json']))
    for o in observations:
        value = json.loads(o['value_json']) if o['value_json'] else None
        field = o['field']
        if field == 'bath_composition' and raw is not None and raw['raw_id'] in ctx._active_docs and ctx._active_docs[raw['raw_id']] is not None:
            section = _roundup_section(ctx._active_docs[raw['raw_id']], raw['canonical_url'] or raw['url'], o['quote'] or '')
            value = sorted(bath_groups.get((o['venue_key'], section), value or []))
        if field == 'hours' and isinstance(value, dict):
            if value.get('hours') == 'open_every_day':
                field, value = 'closures', '연중무휴'
            else:
                matches = [r for r in field_rules.extract(o['quote'] or '')
                           if r['field'] == 'hours' and r['value'].get('hours') == value.get('hours')]
                if len(matches) == 1:
                    qualifiers = matches[0]['value'].copy()
                    if qualifiers.get('scope') == 'unspecified': qualifiers.pop('scope', None)
                    value = {**value, **qualifiers}
        source_url = o['source_url']
        source_type = ('third_party' if source_url and (is_naver(source_url) or is_korean_news(source_url))
                       else o['source_type'])
        label = o['label_status']
        if field == 'price_day_pass':
            decision = prices.classify_day_pass(value, o['quote'])
            value = decision.value
            if decision.ambiguous:
                label = 'unverified'
        cid = _add_candidate(ctx.db, w, 'active:' + o['venue_key'], field, value, o['unit'], label,
                       source_type, source_url, o['quote'], json.loads(o['locator']) if o['locator'] else None, o['obs_id'], w['fetched_at'])
        venue = ctx.active.execute('SELECT * FROM venues WHERE venue_key=?', (o['venue_key'],)).fetchone()
        reason = _active_obs_verdict(ctx, o, raw, venue)
        if reason:
            ctx.db.execute("UPDATE candidates SET verdict='rejected', verdict_reason=? WHERE cand_id=?",
                           (reason, cid))

def extract(ctx, cursor):
    """Reuse hanset_active observations (rule extractor fields.py) and run the same deterministic
    rules over the curated CSV text and official snippets."""
    db, n = ctx.db, 0
    items = db.execute("""SELECT * FROM work_items WHERE seq>? AND changed IS NOT NULL
        AND origin!='official_snippet' ORDER BY seq LIMIT ?""", (int(cursor or 0), ctx.batch)).fetchall()
    csv_rows = _load_csv_rows(ctx)
    for w in items:
        if w['origin'] == 'active_store' and ctx.active is not None:
            _extract_active_item(ctx, w)
        elif w['origin'] == 'verified_csv' and w['item_id'] in csv_rows:
            line, row = csv_rows[w['item_id']]
            _extract_csv_item(db, w, line, row)
        cursor = w['seq']; n += 1
    if ctx.snippets:
        branches = _snippet_branches(ctx)
        for w in db.execute("SELECT * FROM work_items WHERE origin='official_snippet' ORDER BY seq").fetchall():
            if item := ctx.snippets.get(w['item_id']):
                # A stable item ID can have new validation, source ownership, or locator metadata.
                db.execute('DELETE FROM candidates WHERE item_id=?', (w['item_id'],))
                _extract_snippet_item(ctx, w, item, branches)
                n += 1
    return str(cursor or 0), n

# 5. entity resolution --------------------------------------------------------
def _record_exclusions(db, at):
    exclusions = {bid: reason for bid, _, reason in onto.excluded_branches(db)}
    db.executemany("INSERT OR IGNORE INTO entity_exclusions VALUES (?,?,?,'v1')",
                   ((bid, reason, at) for bid, reason in exclusions.items()))
    # A metadata correction can retire the last branch of a formerly valid brand.
    db.execute("""INSERT OR IGNORE INTO entity_exclusions
        SELECT v.entity_id, 'obsolete_brand', ?, 'v1' FROM eligible_entities v
        WHERE v.entity_type='venue' AND v.kind LIKE 'brand:%'
          AND NOT EXISTS (SELECT 1 FROM eligible_entities b
                          WHERE b.parent_id=v.entity_id AND b.entity_type='branch')""", (at,))
    return exclusions


def reject_ineligible_subjects(db, at):
    """Record decisions even for previously resolved subjects and fresh observations."""
    exclusions = _record_exclusions(db, at)
    for row in db.execute("SELECT * FROM candidate_branches WHERE origin='active_store'").fetchall():
        reason = row['resolution']
        if reason not in ('not_sauna', 'not_a_venue'):
            reason = exclusions.get(row['branch_id']) or onto.subject_reason(row)
        if not reason:
            continue
        ref = row['subject_ref']
        if row['resolution'] != reason:
            db.execute('UPDATE candidate_branches SET resolution=?, updated_at=? WHERE subject_ref=?',
                       (reason, at, ref))
        db.execute('''INSERT OR IGNORE INTO subject_rejections
                      SELECT DISTINCT item_id, subject_ref, ?, ? FROM candidates WHERE subject_ref=?''',
                   (reason, at, ref))
        db.execute("""UPDATE candidates SET verdict='rejected', verdict_reason=?
                      WHERE subject_ref=? AND (verdict IS NOT 'rejected' OR verdict_reason IS NOT ?)""",
                   (reason, ref, reason))
    return exclusions


def _foreign(row):
    return bool(FOREIGN_CITY.search((row['city'] or '') + ' ' + (row['name'] or ''))
                or row['website'] and collection_denial(row['website']) in ('foreign_branch', 'foreign_event'))


def _compatible(db, c, bid):
    if not bid or _foreign(c):
        return False
    site = c['website']
    for city, other in db.execute("""SELECT city,website FROM candidate_branches
            WHERE branch_id=? AND subject_ref!=? AND (origin='verified_csv' OR resolution='new')""",
            (bid, c['subject_ref'])):
        if city and c['city'] and city.casefold() != c['city'].casefold():
            return False
        if site and other and onto.brand_domain(site) and onto.brand_domain(other):
            if onto.brand_domain(site) != onto.brand_domain(other):
                return False
            a, b = _branch_path(site), _branch_path(other)
            if a and b and not (a == b or a.startswith(b + '/') or b.startswith(a + '/')):
                return False
    return True


def _contested_ownership(db, subject_ref, branch):
    """A branch that was accepted can later be claimed by another subject with the
    same site or the same domain in a different city. That change must invalidate
    the earlier source check instead of reusing its cached verdict. A subject that
    is itself excluded as a non-venue is never a competing owner."""
    if not branch or not branch['website']:
        return False
    site_key = _url_key(branch['website'])
    dom = onto.brand_domain(branch['website'])
    for other in db.execute("""SELECT branch_id, website, city, name, name_ko, resolution
                               FROM candidate_branches
                               WHERE subject_ref != ? AND website IS NOT NULL""", (subject_ref,)).fetchall():
        if other['resolution'] in ('not_sauna', 'not_a_venue') or onto.subject_reason(other):
            continue  # a rejected non-venue is not a competing owner
        if branch['branch_id'] and other['branch_id'] and other['branch_id'] == branch['branch_id']:
            continue  # a merged alias of the same branch, not a competing owner
        same_site = bool(site_key and site_key == _url_key(other['website']))
        same_domain_conflict = bool(dom and onto.brand_domain(other['website']) == dom
                                    and (other['city'] or '').casefold() != (branch['city'] or '').casefold())
        if same_site or same_domain_conflict:
            return True
    return False


def _revisit_sources(ctx, at):
    """Revoke only the affected evidence. Keep history and unrelated branch aliases."""
    db = ctx.db
    revision, retired = decisions.snapshot(decisions.directory(ctx.active))
    scope = deterministic_id(POLICY_VERSION, sorted(ctx.directories or ()))
    checked = 0
    for c in db.execute("""SELECT c.*,w.canonical_url,w.source_url AS original FROM candidates c
            JOIN work_items w USING(item_id) WHERE w.origin='active_store'
            AND (c.verdict='accepted' OR c.verdict IS NULL)""").fetchall():
        url = c['source_url']
        raw = ctx.active.execute('SELECT * FROM raw_documents WHERE raw_id=?', (c['item_id'],)).fetchone() if ctx.active is not None else None
        urls = [url, c['canonical_url'], c['original']]
        obs = ctx.active.execute('SELECT * FROM observations WHERE obs_id=?',
                                 (c['origin_ref'],)).fetchone() if ctx.active is not None else None
        if obs:
            urls.append(obs['source_url'])
        if raw:
            urls.extend((raw['url'], raw['canonical_url'], raw['parent_url']))
        branch = db.execute('SELECT * FROM candidate_branches WHERE subject_ref=?', (c['subject_ref'],)).fetchone()
        invalid = bool(branch and (_foreign(branch) or c['branch_id'] and
                       (branch['branch_id'] != c['branch_id'] or not _compatible(db, branch, c['branch_id']))
                       or _contested_ownership(db, c['subject_ref'], branch)))
        if obs and c['source_type'] == 'own_site':
            invalid |= obs['source_type'] != 'own_site' or obs['source_url'] != url
        denied = any(u and (collection_denial(u) or decisions.key(u) in retired) for u in urls)
        invalid |= _held(db, c['origin_ref']) or (c['source_type'] in ('own_site','official_directory') and (
            not official_site(url, directories=ctx.directories or ()) or c['source_type'] == 'official_directory'))
        saved = _validation_metadata(c['locator'])
        if ctx.active is not None and not denied:
            if saved:
                if obs:
                    current = _stored_validation(ctx, obs)
                    if current.get('version') and current['reason']:
                        invalid = True
                if saved['version'] == 1:
                    venue = ctx.active.execute('SELECT * FROM venues WHERE venue_key=?',
                                             (c['subject_ref'].removeprefix('active:'),)).fetchone()
                    website = venue and venue['website']
                    invalid |= bool(website and (is_collect_denied(website) or c['source_type'] == 'own_site'
                                    and registrable_domain(url) != registrable_domain(website)))
                    # Legacy evidence hashes identify a quote, never its country.
                    # A retained page can resolve a foreign branch or athlete.
                    if raw and raw['blob_path'] and not denied and obs and not getattr(ctx, 'structured_only', False):
                        verdict = _active_obs_verdict(ctx, obs, raw, venue)
                        invalid |= verdict in ('personal_data', 'foreign_document', 'unattributed_event')
        # The cache key must include the current ownership/attribution verdict,
        # otherwise a later ownership change reuses the earlier accepted result.
        stamp = deterministic_id(scope, urls, obs['locator'] if obs else None,
                                 branch['website'] if branch else None, c['source_type'], c['origin_ref'], c['branch_id'], c['locator'], invalid)
        if not invalid and db.execute("""SELECT 1 FROM source_checks WHERE cand_id=? AND
                policy_version=? AND revision=? AND evidence_key=?""",
                (c['cand_id'], POLICY_VERSION, revision, stamp)).fetchone():
            continue
        db.execute('INSERT OR REPLACE INTO source_checks VALUES (?,?,?,?)',
                   (c['cand_id'], POLICY_VERSION, revision, stamp))
        checked += int(c['verdict'] == 'accepted')
        if not denied and not invalid:
            continue
        db.execute('INSERT OR IGNORE INTO source_holds VALUES (?,?,?,?)',
                   (c['origin_ref'], POLICY_VERSION, 'denied_source' if denied else 'attribution_unconfirmed', at))
        db.execute("""UPDATE candidates SET verdict='rejected',verdict_reason='source_policy',
                      branch_id=NULL WHERE cand_id=?""", (c['cand_id'],))
        for fact in db.execute('''SELECT * FROM facts WHERE effective_to IS NULL
                AND origin_ref=?''', (c['origin_ref'],)).fetchall():
            closed = max(fact['effective_from'], at)
            db.execute("""UPDATE facts SET effective_to=?, closed_reason='evidence_removed'
                          WHERE fact_id=?""", (closed, fact['fact_id']))
            db.execute('INSERT OR IGNORE INTO corrections VALUES (?,?,?,?,?,?,?)',
                       (deterministic_id('corr', fact['fact_id'], None), fact['entity_id'], fact['attribute'],
                        fact['fact_id'], None, 'evidence_removed', closed))
    for ref, url, name, city in db.execute("""SELECT subject_ref,website,name,city FROM candidate_branches
        WHERE origin='active_store' AND
        coalesce(resolution,'') NOT IN ('not_a_venue','not_sauna','source_policy')""").fetchall():
        affected = db.execute("""SELECT 1 FROM candidates WHERE subject_ref=?
                       AND verdict_reason='source_policy'""", (ref,)).fetchone()
        if (url and (is_collect_denied(url) or decisions.key(url) in retired)) or affected or FOREIGN_CITY.search((city or '') + ' ' + (name or '')):
            db.execute("""UPDATE candidate_branches SET branch_id=NULL,resolution='source_policy',updated_at=?
                WHERE subject_ref=? AND NOT EXISTS (SELECT 1 FROM candidates WHERE subject_ref=?
                AND (verdict='accepted' OR verdict IS NULL) AND source_type='own_site')""", (at, ref, ref))


    return checked


def entity_resolution(ctx, cursor):
    """CSV rows are the curated branch list. An active-bot venue joins a CSV branch only on an exact
    branch-keeping name match or the exact same website URL. Same domain alone (e.g. two hotels of one
    chain) is never merged; it goes to review. Article/listicle 'venues' without a venues row stay unresolved."""
    db, at, n = ctx.db, onto.now_iso(ctx.clock), 0
    reject_ineligible_subjects(db, at)
    _revisit_sources(ctx, at)
    rows = db.execute("""SELECT * FROM candidate_branches WHERE branch_id IS NULL
        AND coalesce(resolution,'') NOT IN ('not_a_venue','not_sauna','source_policy')
        ORDER BY origin DESC, subject_ref""").fetchall()
    for c in rows:  # verified_csv first (DESC on origin)
        if _owner_excluded(c['name'], c['name_ko'], c['website']):
            continue
        if c['origin'] == 'verified_csv':
            bid = _make_branch(db, c, ctx.clock); res = 'csv_seed'
        else:
            bid, res = _match(db, c)
            if bid is None and res == 'new':
                bid = _make_branch(db, c, ctx.clock)
        db.execute('UPDATE candidate_branches SET branch_id=?, resolution=?, updated_at=? WHERE subject_ref=?', (bid, res, at, c['subject_ref'])); n += 1
    # candidates whose subject has no candidate_branches row (listicle pages) -> review, not loaded
    for (subject,) in db.execute('''SELECT DISTINCT subject_ref FROM candidates WHERE branch_id IS NULL AND verdict IS NULL
            AND subject_ref NOT IN (SELECT subject_ref FROM candidate_branches)''').fetchall():
        db.execute('INSERT OR IGNORE INTO review_queue VALUES (?,?,?,?,?,?)', (deterministic_id('rq', 'unresolved', subject), 'unresolved_subject', subject,
                   json.dumps({'reason': 'observation subject is not a venue record (likely an article/list page); not merged into any branch'}, ensure_ascii=False), 'open', at))
        db.execute("UPDATE candidates SET verdict='rejected', verdict_reason='unresolved_subject' WHERE subject_ref=? AND verdict IS NULL", (subject,))
    db.execute("""UPDATE candidates SET branch_id=(SELECT branch_id FROM candidate_branches b
        WHERE b.subject_ref=candidates.subject_ref) WHERE branch_id IS NULL
        AND coalesce(verdict_reason,'') NOT IN ('not_a_venue','not_sauna','source_policy')""")
    return cursor, n

def _url_key(u):
    try: return canonicalize(u).rstrip('/').replace('http://', 'https://')
    except Exception: return None

def _match(db, c):
    if _foreign(c):
        return None, 'source_policy'
    keys = {onto.branch_key(c['name']), onto.branch_key(c['name_ko'])} - {''}
    hits = {row[0] for k in keys for row in db.execute('''SELECT a.entity_id FROM aliases a
            JOIN eligible_entities e USING(entity_id) WHERE e.entity_type='branch' AND a.normalized=?''', (k,))}
    dom = onto.brand_domain(c['website'])
    if len(hits) == 1:
        bid = next(iter(hits))
        if _compatible(db, c, bid):
            return bid, 'name_exact'
    if dom:
        u = _url_key(c['website'])
        hit = db.execute("SELECT entity_id FROM external_ids JOIN eligible_entities USING(entity_id) WHERE system='website' AND external_id=?", (u,)).fetchall()
        if len(hit) == 1 and _compatible(db, c, hit[0][0]): return hit[0][0], 'website_exact'
        same = db.execute("SELECT entity_id FROM external_ids JOIN eligible_entities USING(entity_id) WHERE system='domain' AND external_id=?", (dom,)).fetchall()
        if same:
            db.execute('INSERT OR IGNORE INTO review_queue VALUES (?,?,?,?,?,?)', (deterministic_id('rq', 'possible_same', c['subject_ref']), 'possible_same_branch', c['subject_ref'],
                       json.dumps({'domain': dom, 'branches': [s[0] for s in same], 'reason': 'same domain only; branches are never auto-merged'}), 'open', onto.now_iso()))
    return (None, 'ambiguous') if hits else (None, 'new')

def _make_branch(db, c, clock):
    dom = onto.brand_domain(c['website'])
    venue = onto.ensure_entity(db, 'venue', None, 'brand:' + (dom or onto.branch_key(c['name'])), name=dom or c['name'], origin=c['origin'], clock=clock)
    bid = onto.ensure_entity(db, 'branch', venue, 'branch', name=c['name'], qualifiers={'key': onto.branch_key(c['name']), 'city': c['city']}, origin=c['origin'], clock=clock)
    for alias, lang in ((c['name'], 'en'), (c['name_ko'], 'ko')): onto.add_alias(db, bid, alias, lang)
    if dom:  # portal URLs are not branch identifiers
        if key := _url_key(c['website']):
            db.execute('INSERT OR IGNORE INTO external_ids VALUES (?,?,?)', (bid, 'website', key))
        db.execute('INSERT OR IGNORE INTO external_ids VALUES (?,?,?)', (bid, 'domain', dom))
    return bid

# 6. evidence verify --------------------------------------------------------
def _excluded_review_source(url):
    """Only valid source hosts can veto reviews. Missing evidence stays open."""
    if not isinstance(url, str) or re.search(r'[\\\s]', url):
        return False
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or '').removesuffix('.')
        return (parsed.scheme in ('http', 'https') and parsed.username is None
                and parsed.port != 0 and '.' in host and domain_host(host) and excluded_host(host))
    except ValueError:
        return False


def evidence_verify(ctx, cursor):
    db, n = ctx.db, _revisit_sources(ctx, onto.now_iso(ctx.clock))
    for c in db.execute('SELECT * FROM candidates WHERE verdict IS NULL AND branch_id IS NOT NULL ORDER BY seq LIMIT ?', (ctx.batch * 20,)).fetchall():
        reason = None
        if not c['source_url'] or not re.match(r'https?://', c['source_url']): reason = 'no_source_url'
        elif is_collect_denied(c['source_url']):
            reason = 'denied_source'
        elif _held(db, c['origin_ref']) or c['source_type'] == 'official_directory' or (
                c['source_type'] == 'own_site' and (ctx.directories is None or
                not official_site(c['source_url'], directories=ctx.directories))):
            reason = 'source_policy'
        elif not (c['quote'] or '').strip() and not _has_validated_evidence(c['locator']):
            reason = 'no_quote'
        elif not c['locator'] or c['locator'] in ('{}', 'null'): reason = 'no_locator'
        elif c['field'] == 'price_day_pass':
            decision = prices.classify_day_pass(json.loads(c['value_json'] or 'null'), c['quote'])
            reason = decision.reason or ('ambiguous_or_unverified_label' if decision.ambiguous else None)
        if not reason:
            if onto.status_for(c['label'], c['source_type']) is None:
                reason = 'ambiguous_or_unverified_label'
            elif c['value_json'] is None:
                reason = 'no_value'
        verdict = 'rejected' if reason else 'accepted'
        db.execute('UPDATE candidates SET verdict=?, verdict_reason=? WHERE cand_id=?', (verdict, reason, c['cand_id']))
        if (reason == 'ambiguous_or_unverified_label' and not _excluded_review_source(c['source_url'])
                and not db.execute("SELECT 1 FROM review_queue WHERE kind='ambiguous_extraction' AND ref=?",
                                   (c['cand_id'],)).fetchone()):
            db.execute('INSERT OR IGNORE INTO review_queue VALUES (?,?,?,?,?,?)', (deterministic_id('rq', 'ambig', c['cand_id']), 'ambiguous_extraction', c['cand_id'],
                       json.dumps({'field': c['field'], 'value': json.loads(c['value_json']) if c['value_json'] else None, 'source_url': c['source_url']}, ensure_ascii=False), 'open', onto.now_iso(ctx.clock)))
        n += 1
    return cursor, n

# 7. state update ------------------------------------------------------------
def state_update(ctx, cursor):
    db, n = ctx.db, 0
    at = onto.now_iso(ctx.clock)
    _revisit_sources(ctx, at)
    exclusions = _close_inapplicable_facts(db, at)
    items = db.execute('''SELECT DISTINCT w.* FROM work_items w JOIN candidates c USING(item_id)
        WHERE w.seq>? AND w.origin!='official_snippet' ORDER BY w.seq LIMIT ?''', (int(cursor or 0), ctx.batch)).fetchall()
    for w in items:
        if db.execute("SELECT 1 FROM candidates WHERE item_id=? AND (verdict IS NULL)", (w['item_id'],)).fetchone():
            break  # upstream not finished for this item; resume next cycle
        _apply_work_item(db, w, ctx.clock, excluded_ids=exclusions, directories=ctx.directories, active=ctx.active)
        cursor = w['seq']; n += 1
    n += _apply_snippet_facts(ctx, at, ctx.snippets, exclusions)
    reconcile_placeholders(db, ctx.clock, exclusions=exclusions)
    onto.refresh_conflicts(db, ctx.clock)
    return str(cursor or 0), n

def _apply_snippet_facts(ctx, at, snippets, exclusions):
    """Reconcile current snippets and their withdrawn slots within one transaction."""
    db, n = ctx.db, 0
    items = db.execute("""SELECT w.*, EXISTS(SELECT 1 FROM candidates c WHERE c.item_id=w.item_id
        AND verdict IS NULL) AS pending FROM work_items w WHERE origin='official_snippet' ORDER BY seq""").fetchall()
    pages = {w['item_id']: w['canonical_url'] for w in items}
    history, open_slots, prior_starts = {}, defaultdict(set), defaultdict(dict)
    for fact in db.execute("""SELECT entity_id, attribute, source_url, origin_ref, effective_from, effective_to
        FROM facts WHERE origin_ref GLOB 'official_snippet:*:*'"""):
        item_id = fact['origin_ref'].rsplit(':', 1)[0]
        slot = (fact['entity_id'], fact['attribute'], fact['source_url'])
        end = fact['effective_to']
        history[item_id] = max(history.get(item_id, ''), end or '')
        starts = prior_starts[pages[item_id]]
        starts[slot[:2]] = max(starts.get(slot[:2], ''), end or fact['effective_from'])
        if fact['effective_to'] is None:
            open_slots[item_id].add(slot)

    replacements = defaultdict(dict)
    for w in items:
        item_id = w['item_id']
        if item_id not in snippets or w['pending']:
            continue
        item = w
        if item_id in history and not open_slots[item_id]:
            # Returning evidence opens a fresh period after the previous withdrawal.
            item = {**dict(w), 'fetched_at': max(at, history[item_id], w['fetched_at'])}
        applied = _apply_work_item(db, item, ctx.clock, excluded_ids=exclusions, active=ctx.active,
                                   prior_starts=prior_starts[w['canonical_url']], removed_at=at)
        open_slots[item_id].difference_update(applied)
        for slot, created in applied.items():
            if created:
                start = db.execute('SELECT effective_from FROM facts WHERE fact_id=?', (created[0],)).fetchone()[0]
                starts = replacements[w['canonical_url']]
                starts[slot[:2]] = min(starts.get(slot[:2], start), start)
        n += 1

    for w in items:
        item_id = w['item_id']
        if item_id in snippets and w['pending']:
            continue
        for eid, attr, url in sorted(open_slots[item_id]):
            end = replacements[w['canonical_url']].get((eid, attr), at)
            onto.apply_snapshot(db, eid, attr, url, [], at=end, clock=ctx.clock, snippet_id=item_id)
    return n

def _apply_work_item(db, w, clock, extra_slots=(), skip_slots=(), *, excluded_ids=(),
                     prior_starts=None, removed_at=None, directories=(), active=None):
    """Apply every accepted candidate of one work item through the temporal state machine.
    extra_slots are (entity_id, attribute, source_url) slots the item used to feed: they get an
    empty snapshot when the new rules no longer produce a value, closing the old facts."""
    groups = {}
    for c in db.execute("SELECT * FROM candidates WHERE item_id=? AND verdict='accepted'", (w['item_id'],)):
        if decisions.denied(active, c['source_url'], w['source_url'],
                            w['canonical_url'] if w['origin'] == 'active_store' else None):
            continue
        if not c['branch_id'] or c['branch_id'] in excluded_ids: continue
        branch = db.execute('SELECT * FROM candidate_branches WHERE subject_ref=?', (c['subject_ref'],)).fetchone()
        if branch and (branch['branch_id'] != c['branch_id'] or not _compatible(db, branch, c['branch_id'])):
            continue
        if (_held(db, c['origin_ref']) or is_collect_denied(c['source_url'])
                or c['source_type'] == 'official_directory'
                or c['source_type'] == 'own_site' and (directories is None or
                    not official_site(c['source_url'], directories=directories))):
            continue
        for etype, kind, q, attr, value, unit in _map_candidate(c, w):
            if value is None: continue
            eid = onto.subject_entity(db, c['branch_id'], etype, kind, q, clock)
            groups.setdefault((eid, attr, c['source_url']), []).append(dict(value=value, unit=unit or c['unit'],
                status=onto.status_for(c['label'], c['source_type']), source_type=c['source_type'], locator=json.loads(c['locator']),
                quote=c['quote'], origin_ref=c['origin_ref'], collected_at=c['observed_at']))
    for key in extra_slots:
        groups.setdefault(key, [])
    snippet_id = w['item_id'] if w['origin'] == 'official_snippet' else None
    applied = {}
    for (eid, attr, url), values in groups.items():
        if (eid, attr, url) in skip_slots:
            continue
        at = max(w['fetched_at'], (prior_starts or {}).get((eid, attr), ''))
        applied[eid, attr, url] = onto.apply_snapshot(db, eid, attr, url, values, at=at, clock=clock,
                                                     snippet_id=snippet_id, removed_at=removed_at)
    return applied

def _map_candidate(candidate, work_item):
    field = candidate['field']
    if field == 'bath_composition' and work_item['origin'] == 'official_snippet':
        field = 'bath_layout'
    return onto.map_field(field, json.loads(candidate['value_json']) if candidate['value_json'] else None)

def _item_slots(db, w, clock, *, accepted_only=True, excluded_ids=(), directories=()):
    """Slots (entity, attribute, source_url) this item currently feeds with accepted values."""
    out = {(r['entity_id'], r['attribute'], r['source_url']) for r in db.execute(
        '''SELECT f.entity_id, f.attribute, f.source_url FROM facts f
           JOIN candidates c ON f.origin_ref=c.origin_ref WHERE c.item_id=?
           AND coalesce(c.verdict_reason,'') NOT IN ('not_sauna','not_a_venue')
           AND f.effective_to IS NULL''', (w['item_id'],))}
    verdict_filter = (" AND verdict='accepted'" if accepted_only else
                      " AND coalesce(verdict_reason,'') NOT IN ('not_sauna','not_a_venue')")
    for c in db.execute("SELECT * FROM candidates WHERE item_id=?" + verdict_filter, (w['item_id'],)).fetchall():
        if not c['branch_id'] or c['branch_id'] in excluded_ids: continue
        branch = db.execute('SELECT * FROM candidate_branches WHERE subject_ref=?', (c['subject_ref'],)).fetchone()
        if branch and (branch['branch_id'] != c['branch_id'] or not _compatible(db, branch, c['branch_id'])):
            continue
        if (_held(db, c['origin_ref']) or is_collect_denied(c['source_url'])
                or c['source_type'] == 'official_directory'
                or c['source_type'] == 'own_site' and (directories is None or
                    not official_site(c['source_url'], directories=directories))):
            continue
        for etype, kind, q, attr, value, unit in _map_candidate(c, w):
            if value is None: continue
            out.add((onto.subject_entity(db, c['branch_id'], etype, kind, q, clock), attr, c['source_url']))
    return out

def _review_counts(db):
    return dict(db.execute("""
        SELECT coalesce(json_extract(details, '$.field'), 'unknown'), count(*)
        FROM review_queue WHERE kind='ambiguous_extraction' AND state='open'
        GROUP BY 1 ORDER BY 1"""))


def _resolve_review(db, review_id, reason, at, counts):
    changed = db.execute("""
        UPDATE review_queue SET state='resolved',
            details=json_set(details, '$.resolution_reason', ?, '$.resolved_at', ?)
        WHERE review_id=? AND state='open' AND kind='ambiguous_extraction'""", (reason, at, review_id))
    if changed.rowcount:
        counts[reason] += 1


def _capture_reviews(db, at, counts):
    pending = []
    for row in db.execute("""
        SELECT r.review_id, r.ref, coalesce(nullif(c.source_url,''),json_extract(r.details,'$.source_url')) url,
               c.item_id, c.origin_ref, c.field, json_extract(c.value_json,'$.amount') amount,
               json_extract(c.value_json,'$.ticket') ticket
        FROM review_queue r LEFT JOIN candidates c ON r.ref=c.cand_id
        WHERE r.kind='ambiguous_extraction' AND r.state='open'""").fetchall():
        if _excluded_review_source(row['url']):
            _resolve_review(db, row['review_id'], 'non_official_source', at, counts)
        elif row['field'] == 'price_day_pass' and row['ticket'] == 'day_pass':
            pending.append(row)
    return pending


def _relink_reviews(db, pending, item_ids):
    # Qualifiers change candidate IDs. Relink before verification so a still
    # ambiguous amount keeps its original review and creation time.
    for old in pending:
        if old['item_id'] not in item_ids:
            continue
        rows = db.execute("""
            SELECT cand_id, value_json FROM candidates WHERE item_id=? AND origin_ref=? AND field=?
              AND json_extract(value_json,'$.amount')=? AND source_url=?""",
            (old['item_id'], old['origin_ref'], old['field'], old['amount'], old['url'])).fetchall()
        if len(rows) != 1:
            continue
        cid, value = rows[0]
        if cid != old['ref']:
            db.execute("""UPDATE review_queue SET ref=?, details=json_set(details,
                          '$.original_value',coalesce(json_extract(details,'$.original_value'),json_extract(details,'$.value')),
                          '$.value',json(?)) WHERE review_id=? AND state='open'""",
                       (cid, value, old['review_id']))
        yield old['review_id'], cid


def _reconcile_reviews(db, linked, at, counts):
    for review_id, cid in linked:
        c = db.execute('SELECT * FROM candidates WHERE cand_id=?', (cid,)).fetchone()
        reason = c['verdict_reason'] or ''
        if reason.startswith('day_pass_'):
            _resolve_review(db, review_id, reason, at, counts)
        elif c['verdict'] == 'accepted':
            value = json.loads(c['value_json'])
            decision = prices.classify_day_pass({**value, 'ticket': 'day_pass'}, c['quote'])
            if decision.reason and value['ticket'] == 'listed_price':
                _resolve_review(db, review_id, decision.reason, at, counts)
            elif value['ticket'] == 'day_pass' and decision.clear_tier and not decision.ambiguous:
                _resolve_review(db, review_id, 'day_pass_scope_resolved', at, counts)


def reextract(ctx):
    ctx.db.execute('SAVEPOINT reextract')
    try:
        result = _reextract(ctx)
        ctx.db.execute('RELEASE reextract')
        return result
    except Exception:
        ctx.db.execute('ROLLBACK TO reextract')
        ctx.db.execute('RELEASE reextract')
        raise

def _reextract(ctx):
    """Re-run curated extraction and active-store relevance checks under the CURRENT rules (run this after
    changing extraction/classification rules; change_detect only processes changed items, so an
    existing DB would otherwise keep the old values). Old candidate rows are re-derived, then the
    state machine closes superseded open facts with correction history — nothing is deleted.
    Idempotent: with unchanged rules a second run only moves last_confirmed_at."""
    if not ctx.csv_path.exists():
        raise FileNotFoundError(f'CSV not found: {ctx.csv_path}')
    db = ctx.db
    csv_rows = _load_csv_rows(ctx)
    snippets = snippet_input.load(ctx.snippets_path)
    branches = _csv_branches(csv_rows)
    at = onto.now_iso(ctx.clock)
    before = _review_counts(db)
    resolutions = Counter()
    pending = _capture_reviews(db, at, resolutions)
    _register_snippets(db, snippets, at)
    if snippets:
        _discover_csv_branches(db, branches, at)
    snippet_branches = _snippet_branches(ctx)
    items = [w for w in db.execute("SELECT * FROM work_items WHERE origin IN ('verified_csv','official_snippet') ORDER BY seq").fetchall()
             if w['origin'] == 'official_snippet' or w['item_id'] in csv_rows]
    if ctx.active is not None:
        ctx._active_docs = {}
        _discover_active_branches(ctx, at, existing_only=True)
        items.extend(db.execute("SELECT * FROM work_items WHERE origin='active_store' ORDER BY seq").fetchall())
        items.sort(key=lambda w: w['seq'])
    exclusions = reject_ineligible_subjects(db, at)
    _revisit_sources(ctx, at)
    slots = {}
    for w in items:
        if w['origin'] != 'official_snippet':
            slots[w['item_id']] = _item_slots(db, w, ctx.clock, directories=ctx.directories, excluded_ids=exclusions)
        db.execute('DELETE FROM candidates WHERE item_id=?', (w['item_id'],))
        if w['item_id'] in csv_rows:
            line, row = csv_rows[w['item_id']]
            _extract_csv_item(db, w, line, row)
        elif w['item_id'] in snippets:
            _extract_snippet_item(ctx, w, snippets[w['item_id']], snippet_branches)
        elif w['origin'] == 'active_store':
            _extract_active_item(ctx, w)
    entity_resolution(ctx, None)
    linked = list(_relink_reviews(db, pending, {w['item_id'] for w in items}))
    while evidence_verify(ctx, None)[1]:
        pass  # verify in batches until every re-derived candidate has a verdict
    _reconcile_reviews(db, linked, at, resolutions)
    _close_inapplicable_facts(db, at, exclusions=exclusions)
    # Re-derive every historical item, but apply only the latest snapshot feeding each
    # active source slot. Replaying old snapshots at today's time would resurrect history.
    latest = {}
    current_slots = {}
    for w in items:
        if w['origin'] == 'active_store':
            keys = slots[w['item_id']] | _item_slots(db, w, ctx.clock, directories=ctx.directories, accepted_only=False, excluded_ids=exclusions)
            current_slots[w['item_id']] = keys
            for key in keys:
                rank = (w['fetched_at'] or '', w['seq'])
                if key not in latest or rank > latest[key][0]:
                    latest[key] = (rank, w['item_id'])
    for w in items:
        if w['origin'] == 'official_snippet':
            continue
        skip = {key for key in current_slots.get(w['item_id'], ()) if latest[key][1] != w['item_id']}
        _apply_work_item(db, {**dict(w), 'fetched_at': at}, ctx.clock,
                         extra_slots=slots[w['item_id']] | current_slots.get(w['item_id'], set()),
                         skip_slots=skip, excluded_ids=exclusions, directories=ctx.directories, active=ctx.active)
    _apply_snippet_facts(ctx, at, snippets, exclusions)
    reconcile_placeholders(db, ctx.clock, exclusions=exclusions)
    onto.refresh_conflicts(db, ctx.clock)
    recompute_views(ctx, None)
    quality_check(ctx, None)
    result = {'items': len(items), 'candidates': sum(db.execute('SELECT count(*) FROM candidates WHERE item_id=?', (w['item_id'],)).fetchone()[0] for w in items)}
    if ctx.active is None:
        result['candidates'] = db.execute("SELECT count(*) FROM candidates WHERE item_id IN (SELECT item_id FROM work_items WHERE origin IN ('verified_csv','official_snippet'))").fetchone()[0]
    if ctx.active is not None:
        result['origins'] = {origin: {'items': sum(w['origin'] == origin for w in items),
            'candidates': sum(db.execute('SELECT count(*) FROM candidates WHERE item_id=?', (w['item_id'],)).fetchone()[0] for w in items if w['origin'] == origin)}
            for origin in ('verified_csv', 'active_store', 'official_snippet')}
        result['active_rejections'] = dict(db.execute("SELECT verdict_reason, count(*) FROM candidates JOIN work_items USING(item_id) WHERE origin='active_store' AND verdict='rejected' GROUP BY verdict_reason").fetchall())
    result['ambiguous_reviews'] = {'before_by_field': before, 'after_by_field': _review_counts(db),
                                   'resolved_by_reason': dict(resolutions)}
    return result


def _close_inapplicable_facts(db, at, *, exclusions=None):
    """Close inapplicable periods before a snapshot can supersede them."""
    if exclusions is None:
        exclusions = _record_exclusions(db, at)
    closed = db.execute("""
        UPDATE facts SET effective_to=max(effective_from, ?),
            closed_reason=CASE s.reason WHEN 'not_sauna' THEN 'not_applicable' ELSE 'not_a_venue' END
        FROM excluded_subtrees s WHERE facts.entity_id=s.entity_id AND effective_to IS NULL
          AND status IN ('unverified','fact','source_claim')
        RETURNING fact_id, entity_id, attribute, status, effective_to
    """, (at,)).fetchall()
    db.executemany('INSERT OR IGNORE INTO corrections VALUES (?,?,?,?,?,?,?)',
                   ((deterministic_id('corr', fid, None), eid, attr, fid, None, 'evidence_removed', closed_at)
                    for fid, eid, attr, status, closed_at in closed if status != 'unverified'))
    return exclusions


def reconcile_placeholders(db, clock=None, *, exclusions=None):
    at = onto.now_iso(clock)
    if exclusions is None:
        exclusions = _close_inapplicable_facts(db, at)
    for (bid,) in db.execute("SELECT entity_id FROM eligible_entities WHERE entity_type='branch'").fetchall():
        if bid in exclusions:
            continue
        for etype, kind, attr in onto.REQUIRED_SLOTS:
            known = db.execute('''SELECT f.fact_id FROM facts f JOIN entities e USING(entity_id) WHERE e.parent_id=? AND e.entity_type=? AND e.kind=?
                AND f.attribute=? AND f.effective_to IS NULL AND f.value_json IS NOT NULL LIMIT 1''', (bid, etype, kind, attr)).fetchone()
            canon = onto.ensure_entity(db, etype, bid, kind, clock=clock)
            if known:
                for (ph,) in db.execute('''SELECT f.fact_id FROM facts f JOIN entities e USING(entity_id) WHERE e.parent_id=? AND e.entity_type=? AND e.kind=?
                        AND f.attribute=? AND f.status='unverified' AND f.effective_to IS NULL''', (bid, etype, kind, attr)).fetchall():
                    db.execute("UPDATE facts SET effective_to=?, superseded_by=?, closed_reason='evidence_found' WHERE fact_id=?", (at, known[0], ph))
                    db.execute('INSERT OR IGNORE INTO corrections VALUES (?,?,?,?,?,?,?)', (deterministic_id('corr', ph, known[0]), canon, attr, ph, known[0], 'evidence_found', at))
            else:
                onto.ensure_placeholder(db, canon, attr, at, clock)

# 8. recompute service views --------------------------------------------------
def recompute_views(ctx, cursor):
    from .query import branch_view
    db, at, n = ctx.db, onto.now_iso(ctx.clock), 0
    for (bid,) in db.execute("SELECT entity_id FROM eligible_entities WHERE entity_type='branch'").fetchall():
        db.execute('''INSERT INTO service_view_cache VALUES (?,?,?) ON CONFLICT(branch_id)
                      DO UPDATE SET view_json=excluded.view_json, computed_at=excluded.computed_at
                      WHERE view_json != excluded.view_json''',
                   (bid, json.dumps(branch_view(db, bid), ensure_ascii=False), at))
        n += 1
    return cursor, n

# 9. quality check -----------------------------------------------------------
def quality_check(ctx, cursor):
    db, at, n = ctx.db, onto.now_iso(ctx.clock), 0
    seen = set()
    checks = ('ai_value_present', 'missing_evidence', 'portal_title_as_name',
              'maintenance_window_as_hours', 'temperature_out_of_range', 'stale_90d',
              'non_sauna_branch_suspect', 'excluded_domain_brand')
    def issue(check, ref, details):
        nonlocal n
        iid = deterministic_id('qi', check, ref)
        seen.add(iid)
        db.execute('''INSERT INTO quality_issues VALUES (?,?,?,?,?,?)
            ON CONFLICT(issue_id) DO UPDATE SET state='open', details=excluded.details''',
            (iid, check, ref, details, 'open', at)); n += 1
    for r in db.execute("SELECT fact_id FROM facts WHERE status='ai_inference' AND effective_to IS NULL"):
        issue('ai_value_present', r[0], 'AI inference must never be served as a value')
    for r in db.execute("SELECT fact_id FROM facts WHERE effective_to IS NULL AND status IN ('fact','source_claim') AND (source_url IS NULL OR (quote IS NULL AND json_extract(evidence_locator, '$.validation.version') IS NULL))"):
        issue('missing_evidence', r[0], 'fact without quote/source')
    for r in db.execute("SELECT f.fact_id, f.value_json FROM facts f WHERE f.attribute='name' AND f.effective_to IS NULL AND f.value_json LIKE '%Visit Seoul%'"):
        issue('portal_title_as_name', r[0], 'directory page title extracted as venue name')
    for r in db.execute("SELECT f.fact_id, f.value_json FROM facts f WHERE f.attribute='open_hours' AND f.effective_to IS NULL AND f.quote LIKE '%maintenance%'"):
        issue('maintenance_window_as_hours', r[0], 'maintenance window extracted as opening hours')
    for r in db.execute("SELECT f.fact_id FROM facts f WHERE f.attribute='temperature_c' AND f.effective_to IS NULL AND f.value_json IS NOT NULL"):
        v = json.loads(db.execute('SELECT value_json FROM facts WHERE fact_id=?', (r[0],)).fetchone()[0])
        vals = v if isinstance(v, list) else [v]
        if any(x < 0 or x > 130 for x in vals): issue('temperature_out_of_range', r[0], str(v))
    for r in db.execute("SELECT fact_id FROM facts WHERE status!='unverified' AND effective_to IS NULL AND last_confirmed_at < datetime('now','-90 days')"):
        issue('stale_90d', r[0], 'not re-confirmed in 90 days')
    for bid, name in db.execute("SELECT entity_id, name FROM eligible_entities WHERE entity_type='branch'"):
        if onto.classify_branch(name) == 'not_sauna':
            issue('non_sauna_branch_suspect', bid, f"{name}: typed sauna by active bot; needs sauna evidence")
    for eid, kind in db.execute("""SELECT entity_id, kind FROM eligible_entities
                                  WHERE entity_type='venue' AND kind LIKE 'brand:%'"""):
        if onto.invalid_brand(kind):
            issue('excluded_domain_brand', eid, 'Excluded domain used as an operator brand')
    for row in db.execute("SELECT issue_id, check_id FROM quality_issues WHERE state='open'").fetchall():
        if row['check_id'] in checks and row['issue_id'] not in seen:
            db.execute("UPDATE quality_issues SET state='resolved' WHERE issue_id=?", (row['issue_id'],))
    return cursor, n

STAGES = [('discover', discover), ('incremental_fetch', incremental_fetch), ('change_detect', change_detect), ('extract', extract),
          ('entity_resolution', entity_resolution), ('evidence_verify', evidence_verify), ('state_update', state_update),
          ('recompute_views', recompute_views), ('quality_check', quality_check)]
