"""Stream canonical, grounded page fragments into durable page receipts."""
import re
import sqlite3
import unicodedata

from hanset_active.extract import fields

from . import CollectError, ModelInvalid, revocations, runtime
from .changes import insert_observation
from .config import MAX_TEXT
from .deepseek import AVAILABILITY_REASONS, MAX_BATCH_ITEMS, Policy, encode_payload, fits, model_only
from .ground import FIELDS, INSTRUCTION, parse_items, payload_items, quote_pattern, redact, secrets, valid_claim_value
from .normalize import stable_json
from .safety import evidence_rejection, remove_personal_text
from .store import (FULL_HASH_VERSION, digest, read_claims, record,
                    remember_web_target_observation, stored_receipt, validated_authorization, web_receipt)
from .web_grants import record_receipt_scope

_SENTENCE_END = re.compile(r'\n|[.!?。](?=\s|[가-힣])')
ASTRA_PAGE_BATCHES = 6


def page_text(text):
    # Newlines occupy one offset, just like spaces in the normalized hash input.
    clean = redact(unicodedata.normalize('NFKC', text))
    return '\n'.join(line for raw in clean.splitlines() if (line := ' '.join(raw.split())))


def _check_astra_page(documents):
    # Count batches for the page alone before sending any fragment.
    batch = []
    batches = 1
    for doc in documents:
        if batch and not batches_fit(payload_items(batch + [doc])):
            batches += 1
            if batches > ASTRA_PAGE_BATCHES:
                raise CollectError('model_input_limit')
            batch.clear()
        batch.append(doc)


def fragments(text):
    safe_text = remove_personal_text(text)
    start = 0
    while len(text) - start > MAX_TEXT:
        end = start + MAX_TEXT
        boundaries = [match.end() for match in _SENTENCE_END.finditer(text, start, end + 1)
                      if match.end() <= end]
        if boundaries:
            cut = boundaries[-1]
        elif text[end].isspace():
            cut = end
        else:
            cut = text.rfind(' ', start, end)
        if cut <= start:
            raise CollectError('model_input_limit')
        yield {'text': safe_text[start:cut], 'offset': start}
        start = cut
        while start < len(text) and text[start].isspace():
            start += 1
    if start < len(text):
        yield {'text': safe_text[start:], 'offset': start}


def batches_fit(items, instruction=INSTRUCTION):
    return len(items) <= MAX_BATCH_ITEMS and fits(encode_payload(items), instruction)


def answer_batch(router, documents, *, split=True):
    from .source_metrics import count, inputs
    from ..util.source_policy import collection_denial
    if not documents:
        return
    allowed = [not any(doc.get(k) and collection_denial(doc[k])
                       for k in ('_source', '_requested', '_parent')) for doc in documents]
    if not all(allowed):
        clean = [doc for ok, doc in zip(allowed, documents) if ok]
        answers = answer_batch(router, clean, split=split) if clean else iter(())
        for ok in allowed:
            if ok:
                yield next(answers)
            else:
                count('denied')
                yield [], [], 'source_unavailable'
        return
    try:
        with inputs('extraction', [(doc.get('_source'), doc.get('_requested'), doc.get('_parent'))
                                   for doc in documents]):
            parsed = router.ask(payload_items(documents), policy=Policy.EXTRACTION, split_child=not split,
                                validate=lambda answer: parse_items(answer, documents, web=True))
    except CollectError as error:
        if isinstance(error, ModelInvalid) and error.partial is not None:
            for item in error.partial:
                yield (*item, None) if item is not None else ([], [], error.reason)
        elif error.reason == 'model_invalid' and split and len(documents) > 1:
            middle = len(documents) // 2
            yield from answer_batch(router, documents[:middle], split=False)
            yield from answer_batch(router, documents[middle:], split=False)
        else:
            yield from (([], [], error.reason) for _ in documents)
    else:
        yield from ((claims, dropped, None) for claims, dropped in parsed)


def rule_claims(documents):
    """Return grounded matches and whether all rule matches could be kept."""
    claims = {}
    complete = True
    credentials = secrets()
    for document in documents:
        piece, offset = document['text'], document['offset']
        for rule in fields.extract(piece):
            field, value, quote = rule['field'], rule['value'], rule['quote']
            if field not in FIELDS or rule['ambiguous'] or not valid_claim_value(field, value):
                complete = False
                continue
            value_json = stable_json(value)
            if not 0 < len(quote) <= 240 or evidence_rejection(quote + '\n' + value_json, credentials):
                complete = False
                continue
            start, end = rule['locator']['char_offsets']
            if not 0 <= start < end <= len(piece):
                complete = False
                continue
            for location in re.finditer(quote_pattern(quote), piece):
                if location.start() <= start < end <= location.end():
                    claims.setdefault((field, value_json), {
                        'field': field, 'value': value, 'quote': quote,
                        'locator': {'char_offsets': [offset + location.start(), offset + location.end()]},
                        'rule_id': rule['rule_id'], 'rules_version': rule['rule_version'],
                    })
                    break
            else:
                complete = False
    return list(claims.values()), complete


def _retire_mismatches(db, row, *, all_versions=False):
    """Only the current inventory may retire its own scope.

    An incomplete snapshot can fetch clues, but cannot revoke a previously
    reviewed page. Compare through the same proof check used on cache reads.
    """
    if row.get('policy_incomplete'):
        return
    scope = row.get('grant_scope') or 'default'
    for prior in db.execute("""SELECT r.* FROM receipts r
            WHERE storage_scope=? AND source_kind='web' AND requested_url=? AND hash_version=? AND binding_current=1
            AND (EXISTS (SELECT 1 FROM web_receipt_scopes WHERE receipt_id=r.receipt_id AND scope=?)
                OR (?='default' AND NOT EXISTS (SELECT 1 FROM web_receipt_scopes WHERE receipt_id=r.receipt_id)))""",
            (scope, row['requested_url'], FULL_HASH_VERSION, scope, scope)).fetchall():
        if (not all_versions and all(prior[k] == row[k] for k in ('venue_id', 'venue_key', 'final_url'))
                and revocations.effective_auth(db, prior, scope) == row['source_authorization']):
            continue
        rid = prior['receipt_id']
        db.execute('UPDATE web_receipt_scopes SET binding_current=0 WHERE receipt_id=? AND scope=?', (rid, scope))
        db.execute('''UPDATE receipts SET binding_current=0 WHERE receipt_id=? AND NOT EXISTS (
            SELECT 1 FROM web_receipt_scopes WHERE receipt_id=? AND binding_current=1)''', (rid, rid))


class WebExtraction:
    def __init__(self, db, ledger, state, router, observe_page):
        self.db, self.ledger, self.state, self.router = db, ledger, state, router
        self.observe_page = observe_page
        self.batch = []
        self.answers = {}
        self.counts = dict(committed=0, pending=0, unchanged=0, rules_fallback=0)
        self.rejections = {}
        self.added = 0
        self.reason = None
        self.grants = None

    def _review_binding(self, row, hold):
        # Exact request identity only. Never infer a grant from a redirect, a
        # similar host/path, or a change of page contents.
        key = row['requested_url']
        previous = self.db.execute("""SELECT * FROM receipts
            WHERE storage_scope=? AND source_kind='web' AND requested_url=? AND hash_version=?
            ORDER BY (content_hash=?) DESC, rowid DESC LIMIT 1""",
            (row.get('grant_scope') or 'default', key, FULL_HASH_VERSION, row['content_hash'])).fetchone()
        if previous is None:
            return hold == 'review'
        if revocations.blocked(self.db, previous, row.get('grant_scope', 'default')):
            return True
        if (not self.grants and previous['disposition'] == 'empty_extraction'
                and previous['content_hash'] == row['content_hash']
                and hold != 'review'):
            # No evidence to reuse. _stored still retires stale authorizations.
            return False
        if self.grants and previous['receipt_id'] in self.grants.rejected:
            return True
        same_venue = (row['venue_id'], row['venue_key']) == (previous['venue_id'], previous['venue_key'])
        stored = revocations.effective_auth(self.db, previous, row.get('grant_scope', 'default'))
        current = validated_authorization(row['url'], row['final_url'], row['source_authorization'],
                                          row['domains'], testing=row['_testing'])
        if (same_venue and previous['final_url'] == row['final_url'] and stored == current
                and (current or hold != 'review')):
            if hold == 'review':
                # Only the original, exact, currently authorized grant can resume.
                runtime.restore_binding(self.ledger, row)
            return False
        # Legacy multi-provider manual targets may represent new work. Never
        # relabel the old receipt: _stored invalidates its binding and
        # record() refuses an upgrade across venues. A review is sticky.
        if (not same_venue and not row.get('_facts_only') and not hold
                and previous['final_url'] == row['final_url'] and current
                and model_only() == ''):
            return False
        with self.db:
            _retire_mismatches(self.db, row, all_versions=True)
        return True

    def offer(self, row):
        """Return true when accepted for extraction or valid cached coverage."""
        if revocations.blocked(self.db, row, row.get('grant_scope') or 'default'):
            return False
        text = row.pop('text')
        layout = page_text(text)
        row['content_hash'] = digest(layout.replace('\n', ' '))
        key, text_hash = row['requested_url'], row['content_hash']
        hold = runtime.retry_hold(self.ledger, row, self.state.clock)
        if self._review_binding(row, hold):
            if hold != 'review':
                self._retry(row, runtime.BINDING_CHANGED)
                self.counts['pending'] += 1
            self.counts['binding_review'] = self.counts.get('binding_review', 0) + 1
            self.observe_page(row['url'], 'binding_review')
            return
        if self.grants:
            self.grants.verify(row)
        if hold in ('cooldown', 'quarantined'):
            self.counts[hold] = self.counts.get(hold, 0) + 1
            self.observe_page(row['url'], hold)
            return
        # The raw legacy digest proves coverage only for an uncut page.
        # A legacy digest equal to the full normalized hash also proves coverage.
        legacy_hash = digest(text) if len(text) <= MAX_TEXT else None
        index = self.ledger.execute('''SELECT receipt_id FROM extraction_cache
            WHERE source_kind='web' AND requested_url=? AND content_hash=? AND scope=?''',
                                    (key, text_hash, row.get('grant_scope') or 'default')).fetchone()
        receipt = None
        if index:
            # The index can also remember a legacy receipt already proven to
            # cover a full page with this normalized hash.
            receipt = self.db.execute('''SELECT * FROM receipts WHERE receipt_id=? AND storage_scope=?
                AND source_kind='web' AND requested_url=?
                AND (hash_version IS NULL OR (hash_version=? AND content_hash=?))
                AND disposition IN ('applied','empty_extraction')''',
                (index[0], row.get('grant_scope') or 'default', key, FULL_HASH_VERSION, text_hash)).fetchone()
        if receipt is None:
            receipt = web_receipt(self.db, key, text_hash, legacy_hash, scope=row.get('grant_scope') or 'default')
        if receipt is not None and revocations.blocked(self.db, receipt, row.get('grant_scope', 'default')):
            return False
        if (receipt is not None and row.get('_refresh') and row['source_authorization']
                and key == row['final_url'] and receipt['hash_version'] == FULL_HASH_VERSION
                and receipt['source_url'] == row['url'] and receipt['authorization_json']
                and revocations.effective_auth(self.db, receipt, row.get('grant_scope', 'default')) == row['source_authorization']
                and receipt['venue_id'] == row['venue_id'] and receipt['venue_key'] == row['venue_key']
                and receipt['binding_current']):
            self.counts['approved_refreshed'] = self.counts.get('approved_refreshed', 0) + 1
        elif receipt is not None:
            self._stored(row, receipt, 'unchanged')
            return True
        remember_web_target_observation(self.db, row['url'], 'pending_extraction', scope=row.get('grant_scope'), content_hash=text_hash,
                                        observed_at=row['seen_at'], testing=row['_testing'],
                                        identity_mode=row.get('identity_mode'))
        runtime.retry_web(self.ledger, row, self.state.clock, 'pending_extraction')
        try:
            documents = list(fragments(layout))
            if model_only() == 'codex':
                _check_astra_page(documents)
        except CollectError as error:
            self._pending(row, error.reason)
            return
        if not documents:
            self._commit(row, [])
            return True
        page = {'row': row, 'documents': documents, 'remaining': len(documents), 'claims': [], 'errors': [],
                'grounding_rejected': False}
        for document in documents:
            document = {**document, '_source': row['final_url'], '_requested': row['requested_url'],
                        '_parent': row.get('parent_url')}
            trial = [item for _, item in self.batch] + [document]
            if self.batch and not batches_fit(payload_items(trial)):
                self.flush()
            self.batch.append((page, document))
            if len(self.batch) == MAX_BATCH_ITEMS:
                self.flush()
        return True

    def flush(self):
        if not self.batch:
            return
        batch, self.batch = [pair for pair in self.batch if not revocations.blocked(
            self.db, pair[0]['row'], pair[0]['row'].get('grant_scope') or 'default')], []
        if not batch:
            return
        # A verified fragment is reusable only within this invocation and page version.
        cached = [self.answers.get((page['row']['requested_url'], page['row']['content_hash'], doc['offset']))
                  for page, doc in batch]
        missing = [doc for (_, doc), answer in zip(batch, cached) if answer is None]
        fresh = answer_batch(self.router, missing)
        for (page, _), answer in zip(batch, cached):
            claims, dropped, error = answer or next(fresh)
            if dropped:
                page['grounding_rejected'] = True
            for reason in dropped:
                self.rejections[reason] = self.rejections.get(reason, 0) + 1
            if error:
                page['errors'].append(error)
            else:
                page['claims'].extend(claims)
            page['remaining'] -= 1
            if page['remaining'] == 0:
                terminal = next((error for error in page['errors'] if error not in AVAILABILITY_REASONS), None)
                if terminal:
                    self._pending(page['row'], terminal)
                elif page['errors']:
                    self._rules_fallback(page['row'], page['documents'], page['errors'][0],
                                         grounding_rejected=page['grounding_rejected'])
                else:
                    self._commit(page['row'], page['claims'], grounding_rejected=page['grounding_rejected'])

    def _rules_fallback(self, row, documents, reason, *, grounding_rejected):
        if revocations.blocked(self.db, row, row.get('grant_scope') or 'default'):
            return
        try:
            claims, complete = rule_claims(documents)
            # The receipt hash folds newlines. Rules use the exact fragment text and offsets.
            input_hash = digest(stable_json(documents))
            self._commit(row, claims, disposition='rules_only', reason=reason, rules_complete=complete,
                         rules_input_hash=input_hash, grounding_rejected=grounding_rejected)
            return
        except (CollectError, sqlite3.Error, ValueError, TypeError, KeyError):
            self.rejections['rules_fallback_error'] = self.rejections.get('rules_fallback_error', 0) + 1
        self._pending(row, reason)

    def _retry(self, row, reason):
        if revocations.blocked(self.db, row, row.get('grant_scope') or 'default'):
            return
        runtime.retry_web(self.ledger, row, self.state.clock, reason,
                          delay=600 if row.get('_facts_only') else 0,
                          immediate_first=not row.get('_facts_only') and model_only() == '')
        self.reason = self.reason or reason

    def _pending(self, row, reason):
        self._retry(row, reason)
        self.counts['pending'] += 1
        self.observe_page(row['url'], 'pending_extraction')

    def _commit(self, row, claims, *, disposition='applied', reason=None, rules_complete=True,
                rules_input_hash=None, grounding_rejected=False):
        if revocations.blocked(self.db, row, row.get('grant_scope') or 'default'):
            return
        stored_as, ids = record(
            self.db, kind='web', url=row['url'], text_hash=row['content_hash'],
            disposition=disposition, claims=claims, venue_id=row['venue_id'], venue_key=row['venue_key'],
            seen_at=row['seen_at'], clock=self.state.clock, requested_url=row['requested_url'],
            final_url=row['final_url'], authorization=row['source_authorization'], domains=row['domains'],
            hash_version=FULL_HASH_VERSION, testing=row['_testing'], facts_only=row.get('_facts_only', False),
            identity_mode=row.get('identity_mode'), grant_scope=row.get('grant_scope'), parent_url=row.get('parent_url'),
            rules_complete=rules_complete, rules_input_hash=rules_input_hash, grounding_rejected=grounding_rejected,
            refresh=row.get('_refresh', False))
        if disposition == 'rules_only' and stored_as == 'duplicate' and row.get('_refresh'):
            self._pending(row, reason)
            return
        if stored_as == 'binding_changed':
            self._pending(row, 'source_binding_changed')
            return
        if stored_as == 'pending_extraction':
            self._pending(row, 'model_grounding_rejected')
            return
        if stored_as == 'no_rule_claims' or (disposition == 'rules_only' and not claims and stored_as == 'duplicate'):
            self._pending(row, reason)
            return
        receipt = stored_receipt(self.db, 'web', row['url'], row['content_hash'], scope=row.get('grant_scope') or 'default')
        from .source_metrics import count
        if stored_as == 'applied':
            if row['source_authorization']:
                count('own_site', row['url'], row['final_url'])
        self.added += len(ids)
        self.state.data['counts']['claims'] += len(ids)
        self.state.save()
        rules_only = receipt['disposition'] == 'rules_only'
        if rules_only:
            self._retry(row, reason)
        self._stored(row, receipt, 'unchanged' if stored_as == 'duplicate' else stored_as)
        if rules_only:
            self.counts['rules_fallback'] += 1

    def _stored(self, row, receipt, disposition):
        from hanset_active.util.urls import is_excluded

        if revocations.blocked(self.db, receipt, row.get('grant_scope', 'default')) or revocations.veto(row):
            return
        unchanged = disposition == 'unchanged'
        rules_only = receipt['disposition'] == 'rules_only'
        key, text_hash = row['requested_url'], row['content_hash']
        scheduling = 'pending_extraction' if rules_only else ('duplicate' if unchanged else disposition)
        remember_web_target_observation(
            self.db, row['url'], scheduling, scope=row.get('grant_scope'),
            content_hash=text_hash, observed_at=row['seen_at'], testing=row['_testing'],
            identity_mode=row.get('identity_mode'))
        authorization = validated_authorization(
            row['url'], row['final_url'], row['source_authorization'], row['domains'], testing=row['_testing'])
        stored_auth = revocations.effective_auth(self.db, receipt, row.get('grant_scope', 'default'))
        venue = row['venue_id'], row['venue_key']
        same_venue = venue == (receipt['venue_id'], receipt['venue_key'])
        same_binding = same_venue and row['final_url'] == receipt['final_url'] and authorization == stored_auth
        claims = (read_claims(self.db, receipt_id=receipt['receipt_id'])
                  if not rules_only and (authorization or not receipt['hash_version']) else [])
        if not receipt['hash_version'] and claims:
            # Legacy receipts rely on their immutable claim venue IDs.
            same_binding = all((claim['venue_id'], claim['venue_key']) == venue for claim in claims)
        if self.grants and receipt['receipt_id'] in self.grants.rejected:
            same_binding = False
        with self.db:
            _retire_mismatches(self.db, dict(row, source_authorization=authorization))
            if row.get('grant_scope') not in (None, 'default') and not receipt['binding_current']:
                same_binding = False
            if same_binding and receipt['hash_version'] and row.get('grant_scope') is not None:
                same_binding = record_receipt_scope(
                    self.db, row['grant_scope'], receipt['receipt_id'], row.get('parent_url'))
            if same_binding and (not receipt['hash_version'] or unchanged) and not row.get('policy_incomplete'):
                self.db.execute('UPDATE receipts SET binding_current=1 WHERE receipt_id=?', (receipt['receipt_id'],))
        if not rules_only:
            if row.get('grant_scope') == 'default' and authorization and same_binding and not is_excluded(
                    row.get('name', ''), row['url'], row['final_url']):
                insert_observation(self.db, row, claims)
            with self.ledger:
                self.ledger.execute("INSERT OR REPLACE INTO extraction_cache VALUES ('web',?,?,?,?)",
                                    (key, text_hash, receipt['receipt_id'], row.get('grant_scope') or 'default'))
            runtime.complete_web(self.ledger, self.state.data['day'], key, disposition, venue=venue, scope=row.get('grant_scope') or 'default')
        self.counts['unchanged' if unchanged else 'committed'] += 1
        self.observe_page(row['url'], 'rules_only' if rules_only and unchanged else disposition)
