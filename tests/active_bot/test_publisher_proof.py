"""Offline publication-time re-verification of official field evidence.

Blocked events must never reach the final artifact; valid changes deploy once
and duplicate replays contribute nothing. The upload re-projection holds stale
inputs. Never run a deployment command here (subprocess seams are faked).
"""
from contextlib import closing
from datetime import datetime, timedelta
import json
import sqlite3
import subprocess

import pytest

from hanset_active.collect import change_feeds, changes, official_review, revocations, store
from hanset_active.collect.diagnostic_db import ledger
from hanset_active.collect.ground import ground
from hanset_active.collect.handoff import Outbox
from hanset_active.collect.official_review import direct_evidence, supporting_evidence
from hanset_active.collect.targets import source_authorization
from hanset_active.util.timeutil import FakeClock, KST
from scripts import auto_publish as publisher
from publish_inputs import current_events
import release_manifest as rm
from tests.test_auto_publish import (
    activate, baseline, batch, calls, ops, receipts, run,
)

LOCAL_DAY = datetime(2026, 12, 20, 4, 15, tzinfo=KST)
LOCAL_URL = 'https://branch.test/fees'
LOCAL_SLUG = 'branch-a'
LOCAL_NAME = 'Branch A'
LOCAL_TARGET = {'venue_id': 'venue-a', 'venue_key': LOCAL_SLUG, 'name': LOCAL_NAME,
                'urls': [LOCAL_URL], 'official_urls': [LOCAL_URL], 'domains': {'branch.test'}}
LOCAL_ALLOWED = [{'venue_id': 'venue-a', 'venue_key': LOCAL_SLUG, 'slugs': [LOCAL_SLUG],
                  'names': [LOCAL_NAME], 'aliases': [], 'official_urls': [LOCAL_URL],
                  'decision': 'allowed', 'decided_on': '2026-12-01'}]


# --- consent helpers ---------------------------------------------------------

def test_consent_approves_query_absent_and_mismatch():
    registry = [
        {'venue_id': 'v', 'venue_key': 'v', 'slugs': ['branch-a'], 'names': ['Branch A'],
         'aliases': [], 'official_urls': ['https://example.test/visit?a=1'],
         'decision': 'allowed', 'decided_on': '2026-11-20'},
        {'venue_id': 'v2', 'venue_key': 'v2', 'slugs': ['branch-b'], 'names': ['Branch B'],
         'aliases': [], 'official_urls': ['https://example.test/visit'],
         'decision': 'allowed', 'decided_on': '2026-11-20'},
    ]
    # An allowed URL without a query matches a candidate with any query.
    assert rm.consent_approves(registry, 'branch-b', 'https://example.test/visit?x=1')
    # An allowed query must match exactly.
    assert not rm.consent_approves(registry, 'branch-a', 'https://example.test/visit?a=2')
    assert rm.consent_approves(registry, 'branch-a', 'https://example.test/visit?a=1')
    # An allowed path is an empty/equal/prefix match.
    assert rm.consent_approves(registry, 'branch-b', 'https://example.test/visit/sub')
    assert not rm.consent_approves(registry, 'branch-b', 'https://example.test/other')
    # Wrong host, wrong slug, and non-web inputs never approve.
    assert not rm.consent_approves(registry, 'branch-b', 'https://other.test/visit')
    assert not rm.consent_approves(registry, 'branch-a', 'https://example.test/visit')
    assert not rm.consent_approves(registry, 'branch-b', 'not-a-url')
    identities = rm.allowed_official_identities(registry)
    assert identities['branch-b'] == {('example.test', '/visit', '')}
    assert identities['branch-a'] == {('example.test', '/visit', 'a=1')}


# --- supporting_evidence unit tests -----------------------------------------

@pytest.fixture
def db(tmp_path):
    ig = tmp_path / 'ig'
    ig.mkdir()
    with closing(store.connect(ig)) as connection:
        yield connection


def _claim(db, *, value=None, at=LOCAL_DAY, target=None, field='price_day_pass', confirmed=True):
    target = target or LOCAL_TARGET
    value = value if value is not None else {'ticket': 'day_pass', 'amount': 15000}
    publisher.synthetic_observation(db, target, at, value, confirmed=confirmed, field=field)
    url = target['urls'][0]
    fingerprint = rm.digest(rm.canonical(value))
    claims = [c for c in store.read_claims(db) if c['source_url'] == url and c['content_hash'] == fingerprint]
    assert claims
    return claims[0]


def _strong_claim(db, *, amount=20000, at=LOCAL_DAY):
    text = f'1일권 {amount:,}원'
    proposed = {'field': 'price_day_pass', 'quote': text, 'value': {'amount': amount, 'ticket': 'day_pass'}}
    kept, _ = ground(text, [proposed], web=True)
    auth = source_authorization(LOCAL_TARGET, LOCAL_URL)
    _, ids = store.record(db, kind='web', url=LOCAL_URL, text_hash=store.digest(text), disposition='applied',
                          claims=kept, venue_id='venue-a', venue_key=LOCAL_SLUG, seen_at=at.isoformat(),
                          requested_url=LOCAL_URL, final_url=LOCAL_URL, authorization=auth,
                          domains=LOCAL_TARGET['domains'], hash_version=store.FULL_HASH_VERSION,
                          grant_scope='default', clock=FakeClock(at))
    return [c for c in store.read_claims(db) if c['claim_id'] in ids][0]


def _event(claim, *, claim_ids=None, requested=None, final=None, value_json=None, comparison_key=None):
    item = changes.normalized_claim(claim)
    return {
        'claim_ids': claim_ids if claim_ids is not None else [claim['claim_id']],
        'requested_url': requested if requested is not None else claim['requested_url'],
        'final_url': final if final is not None else claim['final_url'],
        'field': claim['field'],
        'qualifier_key': item['qualifier_key'],
        'new_value_json': value_json if value_json is not None else item['value_json'],
        'new_comparison_key': comparison_key if comparison_key is not None else item['comparison_key'],
    }


def test_supporting_evidence_valid_facts_only(db):
    claim = _claim(db)
    assert direct_evidence(claim, LOCAL_DAY)
    got, reason = supporting_evidence({claim['claim_id']: claim}, _event(claim), LOCAL_DAY)
    assert got is claim and reason is None


def test_supporting_evidence_valid_strong_quote(db):
    claim = _strong_claim(db)
    assert direct_evidence(claim, LOCAL_DAY)
    got, reason = supporting_evidence({claim['claim_id']: claim}, _event(claim), LOCAL_DAY)
    assert got is claim and reason is None


def test_supporting_evidence_claim_missing(db):
    claim = _claim(db)
    got, reason = supporting_evidence({claim['claim_id']: claim}, _event(claim, claim_ids=[]), LOCAL_DAY)
    assert got is None and reason == 'claim_missing'


def test_supporting_evidence_redirect(db):
    claim = _claim(db)
    event = _event(claim, requested=LOCAL_URL, final='https://branch.test/other')
    got, reason = supporting_evidence({claim['claim_id']: claim}, event, LOCAL_DAY)
    assert got is None and reason == 'redirect'


def test_supporting_evidence_branch_mismatch(db):
    claim = _claim(db)
    event = _event(claim, requested='https://branch.test/other', final='https://branch.test/other')
    got, reason = supporting_evidence({claim['claim_id']: claim}, event, LOCAL_DAY)
    assert got is None and reason == 'branch_mismatch'


def test_supporting_evidence_evidence_mismatch(db):
    claim = _claim(db)
    event = _event(claim, value_json='mismatched', comparison_key='mismatched')
    got, reason = supporting_evidence({claim['claim_id']: claim}, event, LOCAL_DAY)
    assert got is None and reason == 'evidence_mismatch'


def test_supporting_evidence_expired(db):
    claim = _claim(db)
    stale = dict(claim, seen_at=(LOCAL_DAY - timedelta(days=100)).isoformat())
    got, reason = supporting_evidence({claim['claim_id']: stale}, _event(claim), LOCAL_DAY)
    assert got is None and reason == 'evidence_expired'


def test_supporting_evidence_model_confirmation_required(db):
    claim = _claim(db)
    unconfirmed = dict(claim, model_confirmed=False)
    got, reason = supporting_evidence({claim['claim_id']: unconfirmed}, _event(claim), LOCAL_DAY)
    assert got is None and reason == 'model_confirmation_required'


def test_supporting_evidence_binding_revoked(db):
    claim = _claim(db)
    revoked = dict(claim, binding_current=0)
    got, reason = supporting_evidence({claim['claim_id']: revoked}, _event(claim), LOCAL_DAY)
    assert got is None and reason == 'binding_revoked'


# --- project integration ----------------------------------------------------

def _stage(root, *, url=LOCAL_URL, slug=LOCAL_SLUG, name=LOCAL_NAME):
    content = root / 'site/content'
    content.mkdir(parents=True)
    venue = {'slug': slug, 'title': name, 'csv': 'saunas', 'kind': '호텔 사우나',
             'location': 'Seoul', 'summary': 'Synthetic example', 'status': 'verified'}
    (content / 'venues.json').write_text(json.dumps({name: {**venue, 'facts': [['요금', '{price}']]}}))
    (content / 'venues_en.json').write_text(json.dumps({slug: {**venue, 'facts': [['Price', '{price}']]}}))
    for fname in ('events', 'events_en', 'foreigner', 'closed_days', 'closed_month', 'ads'):
        (content / (fname + '.json')).write_text('{}')
    (root / 'boxes.csv').write_text('name,website,drop_in_price_krw\n')
    (root / 'events.csv').write_text('name\n')
    (root / 'saunas.csv').write_text(
        f'name,confidence,price_krw,source_url,website,city,last_verified\n'
        f'{name},high official,15000,{url},{url},Seoul,2026-12-01\n')


def _build(tmp_path, value, at, *, confirmed=True, field='price_day_pass'):
    data = tmp_path / 'data'
    root = tmp_path / 'checkout'
    ig = data / 'ig'
    for sub in ('active', 'twin'):
        (data / sub).mkdir(parents=True, exist_ok=True)
    ig.mkdir(parents=True, exist_ok=True)
    root.mkdir(parents=True, exist_ok=True)
    (ig / 'site_slug_map.json').write_text(json.dumps(
        {LOCAL_TARGET['venue_id']: {'venue_key': LOCAL_TARGET['venue_key'],
                                    'site_slug': LOCAL_TARGET['venue_key']}}))
    outbox = Outbox(data)
    with closing(store.connect(ig)) as connection:
        # A baseline observation is not itself a publication event.
        publisher.synthetic_observation(connection, LOCAL_TARGET, at - timedelta(days=1),
                                        {'ticket': 'day_pass', 'amount': 15000}, field=field)
        publisher.synthetic_observation(connection, LOCAL_TARGET, at, value, confirmed=confirmed, field=field)
        export = change_feeds.export_changes(connection, ig)
        request = outbox.prepare(ig, export, at, job='daily_collect')
        if request:
            outbox.expose(request)
    if request is None:
        return data, root, ig, outbox, {}, [], None
    candidates, proposals = publisher.verified_artifacts(outbox, request)
    return data, root, ig, outbox, candidates, proposals, request


def test_promotion_and_change_detection_separation_trace(tmp_path):
    data, root, ig, outbox, candidates, proposals, request = _build(
        tmp_path, {'ticket': 'day_pass', 'amount': 17000}, LOCAL_DAY)
    assert request is not None
    cid = request['change_ids'][0]
    mapping = publisher.validate_mapping(ig)
    # A clean own_site event passes current_events (promotion never feeds the outbox).
    with ledger(ig / 'collector.sqlite3') as db:
        events, holds = current_events(db, {cid}, LOCAL_DAY.date(), LOCAL_DAY)
    assert cid in events and not holds
    # (1) No approval URL: the consent gate holds the candidate.
    stage = tmp_path / 'stage'
    _stage(stage)
    with ledger(ig / 'collector.sqlite3') as db:
        _, _, applied, _, notes = publisher.PublicationInputs(stage).project(
            db, candidates, proposals, mapping, [], [], LOCAL_DAY.date(), LOCAL_DAY)
    assert applied == set() and any(reason == 'approval_url_missing' for reason, _ in notes)
    # (2) Withdrawn: the outbox current() check blocks it before projection.
    with closing(store.connect(ig)) as connection, connection:
        revocations.mark(connection, 'event', cid, 'foreign_document')
        revocations.retire_changes(connection)
    assert not outbox.current(request)


def test_no_consent_row_holds_candidate(tmp_path):
    data, root, ig, outbox, candidates, proposals, request = _build(
        tmp_path, {'ticket': 'day_pass', 'amount': 17000}, LOCAL_DAY)
    assert request is not None
    stage = tmp_path / 'stage'
    _stage(stage)
    mapping = publisher.validate_mapping(ig)
    with ledger(ig / 'collector.sqlite3') as db:
        _, _, applied, _, notes = publisher.PublicationInputs(stage).project(
            db, candidates, proposals, mapping, [], [], LOCAL_DAY.date(), LOCAL_DAY)
    assert applied == set()
    assert any(reason == 'approval_url_missing' for reason, _ in notes)


def test_wrong_branch_url_holds_candidate(tmp_path):
    data, root, ig, outbox, candidates, proposals, request = _build(
        tmp_path, {'ticket': 'day_pass', 'amount': 17000}, LOCAL_DAY)
    assert request is not None
    stage = tmp_path / 'stage'
    _stage(stage)
    mapping = publisher.validate_mapping(ig)
    wrong = [dict(LOCAL_ALLOWED[0], official_urls=['https://branch.test/other'])]
    with ledger(ig / 'collector.sqlite3') as db:
        _, _, applied, _, notes = publisher.PublicationInputs(stage).project(
            db, candidates, proposals, mapping, [], wrong, LOCAL_DAY.date(), LOCAL_DAY)
    assert applied == set()
    assert any(reason == 'approval_url_missing' for reason, _ in notes)


def test_expired_evidence_holds_candidate(tmp_path):
    data, root, ig, outbox, candidates, proposals, request = _build(
        tmp_path, {'ticket': 'day_pass', 'amount': 17000}, LOCAL_DAY)
    assert request is not None
    stage = tmp_path / 'stage'
    _stage(stage)
    mapping = publisher.validate_mapping(ig)
    now = LOCAL_DAY + timedelta(days=100)
    with ledger(ig / 'collector.sqlite3') as db:
        _, _, applied, _, notes = publisher.PublicationInputs(stage).project(
            db, candidates, proposals, mapping, [], LOCAL_ALLOWED, now.date(), now)
    assert applied == set()
    assert any(reason == 'evidence_expired' for reason, _ in notes)


def test_declined_venue_aborts_projection(tmp_path):
    data, root, ig, outbox, candidates, proposals, request = _build(
        tmp_path, {'ticket': 'day_pass', 'amount': 17000}, LOCAL_DAY)
    assert request is not None
    stage = tmp_path / 'stage'
    _stage(stage)
    mapping = publisher.validate_mapping(ig)
    declined = [{'venue_id': 'declined', 'venue_key': 'declined', 'slugs': [LOCAL_SLUG],
                 'names': [LOCAL_NAME], 'aliases': [], 'official_urls': [LOCAL_URL],
                 'decision': 'declined', 'decided_on': '2026-12-01'}]
    with ledger(ig / 'collector.sqlite3') as db:
        with pytest.raises(rm.GateError) as err:
            publisher.PublicationInputs(stage).project(
                db, candidates, proposals, mapping, [], declined, LOCAL_DAY.date(), LOCAL_DAY)
    assert err.value.gate == 'consent' and err.value.reason == 'excluded_venue'


def test_duplicate_mapping_rejected(tmp_path):
    data, root, ig, outbox, candidates, proposals, request = _build(
        tmp_path, {'ticket': 'day_pass', 'amount': 17000}, LOCAL_DAY)
    assert request is not None
    (ig / 'site_slug_map.json').write_text(
        '{"venue-a": {"venue_key": "branch-a", "site_slug": "branch-a"},'
        ' "venue-a": {"venue_key": "branch-a", "site_slug": "branch-b"}}')
    with pytest.raises(rm.GateError) as err:
        publisher.validate_mapping(ig)
    assert err.value.gate == 'mapping'


def test_valid_change_applies_and_materializes(tmp_path):
    data, root, ig, outbox, candidates, proposals, request = _build(
        tmp_path, {'ticket': 'day_pass', 'amount': 17000}, LOCAL_DAY)
    assert request is not None
    stage = tmp_path / 'stage'
    _stage(stage)
    mapping = publisher.validate_mapping(ig)
    with ledger(ig / 'collector.sqlite3') as db:
        inputs = publisher.PublicationInputs(stage)
        slots, _, applied, _, notes = inputs.project(
            db, candidates, proposals, mapping, [], LOCAL_ALLOWED, LOCAL_DAY.date(), LOCAL_DAY)
        assert applied == set(request['change_ids']) and not notes
        assert 'saunas.csv' in inputs.materialize()
    assert '17000' in (stage / 'saunas.csv').read_text()


def test_consent_version_change_holds_candidate(tmp_path):
    data, root, ig, outbox, candidates, proposals, request = _build(
        tmp_path, {'ticket': 'day_pass', 'amount': 17000}, LOCAL_DAY)
    assert request is not None
    cid = request['change_ids'][0]
    stage = tmp_path / 'stage'
    _stage(stage)
    mapping = publisher.validate_mapping(ig)
    with ledger(ig / 'collector.sqlite3') as db:
        inputs = publisher.PublicationInputs(stage)
        slots, _, applied, _, notes = inputs.project(
            db, candidates, proposals, mapping, [], LOCAL_ALLOWED, LOCAL_DAY.date(), LOCAL_DAY)
        assert applied == {cid} and not notes
        assert 'saunas.csv' in inputs.materialize()
    # Re-project the carried slot after the operator removes the allowed URL.
    with ledger(ig / 'collector.sqlite3') as db:
        replay = publisher.PublicationInputs(stage)
        slots2, _, applied2, _, notes2 = replay.project(
            db, candidates, proposals, mapping, slots, [], LOCAL_DAY.date(), LOCAL_DAY)
    assert applied2 == set()
    assert any(reason == 'approval_url_missing' for reason, _ in notes2)
    assert slots2 == slots  # the prior slot is kept at its last good value
    assert '17000' in (stage / 'saunas.csv').read_text()


def test_maintained_slot_hold_vs_revert(tmp_path):
    data, root, ig, outbox, candidates, proposals, request = _build(
        tmp_path, {'ticket': 'day_pass', 'amount': 17000}, LOCAL_DAY)
    assert request is not None
    cid = request['change_ids'][0]
    stage = tmp_path / 'stage'
    _stage(stage)
    mapping = publisher.validate_mapping(ig)
    with ledger(ig / 'collector.sqlite3') as db:
        inputs = publisher.PublicationInputs(stage)
        slots, _, applied, _, _ = inputs.project(
            db, candidates, proposals, mapping, [], LOCAL_ALLOWED, LOCAL_DAY.date(), LOCAL_DAY)
        assert applied == {cid}
        assert 'saunas.csv' in inputs.materialize()
    # Evidence becomes stale: the carried slot is held, never reverted.
    now = LOCAL_DAY + timedelta(days=100)
    with ledger(ig / 'collector.sqlite3') as db:
        replay = publisher.PublicationInputs(stage)
        slots2, _, applied2, _, notes2 = replay.project(
            db, candidates, proposals, mapping, slots, LOCAL_ALLOWED, now.date(), now)
    assert slots2 == slots and any(reason == 'evidence_expired' for reason, _ in notes2)
    assert '17000' in (stage / 'saunas.csv').read_text()
    # Confirmed withdrawal: the carried slot reverts to base.
    with closing(store.connect(ig)) as connection, connection:
        changes.process_pending(connection, [])
    with ledger(ig / 'collector.sqlite3') as db:
        replay = publisher.PublicationInputs(stage)
        slots3, _, applied3, _, _ = replay.project(
            db, candidates, proposals, mapping, slots, LOCAL_ALLOWED, LOCAL_DAY.date(), LOCAL_DAY)
        replay.materialize()
    assert slots3 == [] and applied3 == set()
    assert '15000' in (stage / 'saunas.csv').read_text() and '17000' not in (stage / 'saunas.csv').read_text()


def test_approval_version_change_after_check(tmp_path, monkeypatch):
    data, root, ig, outbox, candidates, proposals, request = _build(
        tmp_path, {'ticket': 'day_pass', 'amount': 17000}, LOCAL_DAY)
    assert request is not None
    stage = tmp_path / 'stage'
    _stage(stage)
    stage_base = tmp_path / 'stage_base'
    _stage(stage_base)
    mapping = publisher.validate_mapping(ig)
    with ledger(ig / 'collector.sqlite3') as db:
        inputs = publisher.PublicationInputs(stage)
        slots, _, applied_publish, _, _ = inputs.project(
            db, candidates, proposals, mapping, [], LOCAL_ALLOWED, LOCAL_DAY.date(), LOCAL_DAY)
        assert 'saunas.csv' in inputs.materialize()
    assert applied_publish == set(request['change_ids'])
    data_sha = rm.data_hash(stage)
    record = {'schema_version': 1, 'manifest': {'applied_data_sha256': data_sha},
              'managed_slots': slots, 'inputs': {}, 'created_at': LOCAL_DAY.isoformat(),
              'ledger': {'schema_version': 1, 'changes': {}}}
    monkeypatch.setenv('HANSET_IG_DIR', str(ig))
    monkeypatch.setenv('HANSET_ACTIVE_DIR', str(data / 'active'))
    monkeypatch.setenv('HANSET_TWIN_DIR', str(data / 'twin'))
    publication = publisher.Publication(data, root)
    deployed = []
    monkeypatch.setattr(publisher, 'checked_command',
                        lambda *a, **k: (deployed.append('deploy') or subprocess.CompletedProcess([], 0)))
    # Publish-time consent is allowed; by upload time the operator removed it.
    monkeypatch.setattr(publisher, 'require_consent', lambda *a: [])
    monkeypatch.setattr(publication, 'current', lambda requests: True)
    failed = []
    monkeypatch.setattr(publication, 'fail_pending', lambda pending, reason: failed.append(reason))
    with pytest.raises(rm.GateError) as err:
        publication.upload(1, 'deploy', 'python', stage, {}, [request], record, '0' * 64,
                           LOCAL_DAY.date().isoformat(), stage_base, applied_publish,
                           candidates, proposals, mapping, [], LOCAL_DAY)
    assert failed == ['publication_revoked']
    assert deployed == []
    assert err.value.gate == 'request' and err.value.reason == 'publication_revoked'
    # The pristine stage was never overwritten with the stale value.
    assert '15000' in (stage_base / 'saunas.csv').read_text()


def test_transient_db_failure_preserves_existing_slots(tmp_path, monkeypatch):
    data, root, ig, outbox, candidates, proposals, request = _build(
        tmp_path, {'ticket': 'day_pass', 'amount': 17000}, LOCAL_DAY)
    assert request is not None
    cid = request['change_ids'][0]
    stage = tmp_path / 'stage'
    _stage(stage)
    mapping = publisher.validate_mapping(ig)
    with ledger(ig / 'collector.sqlite3') as db:
        inputs = publisher.PublicationInputs(stage)
        slots, _, applied, _, _ = inputs.project(
            db, candidates, proposals, mapping, [], LOCAL_ALLOWED, LOCAL_DAY.date(), LOCAL_DAY)
        assert applied == {cid}
        assert 'saunas.csv' in inputs.materialize()
    # A transient read failure propagates fail-closed (never a batch revert).
    real = official_review.supporting_evidence

    def flaky(claims_by_id, event, now):
        raise sqlite3.Error('transient db failure')

    monkeypatch.setattr(official_review, 'supporting_evidence', flaky)
    with pytest.raises(sqlite3.Error):
        with ledger(ig / 'collector.sqlite3') as db:
            publisher.PublicationInputs(stage).project(
                db, candidates, proposals, mapping, slots, LOCAL_ALLOWED, LOCAL_DAY.date(), LOCAL_DAY)
    assert '17000' in (stage / 'saunas.csv').read_text()
    monkeypatch.setattr(official_review, 'supporting_evidence', real)
    # The retry preserves the maintained slot (no silent batch delete).
    with ledger(ig / 'collector.sqlite3') as db:
        replay = publisher.PublicationInputs(stage)
        slots2, _, _, _, _ = replay.project(
            db, candidates, proposals, mapping, slots, LOCAL_ALLOWED, LOCAL_DAY.date(), LOCAL_DAY)
    assert slots2 == slots
    assert '17000' in (stage / 'saunas.csv').read_text()


def test_past_item_without_public_evidence_is_not_auto_approved(tmp_path):
    data, root, ig, outbox, candidates, proposals, request = _build(
        tmp_path, {'ticket': 'day_pass', 'amount': 17000}, LOCAL_DAY)
    assert request is not None
    cid = request['change_ids'][0]
    stage = tmp_path / 'stage'
    _stage(stage)
    mapping = publisher.validate_mapping(ig)
    # Evidence has aged out: the carried change_id is never re-applied as a
    # new candidate, and the carried slot keeps the last good value.
    now = LOCAL_DAY + timedelta(days=100)
    with ledger(ig / 'collector.sqlite3') as db:
        inputs = publisher.PublicationInputs(stage)
        slots, _, applied, _, notes = inputs.project(
            db, candidates, proposals, mapping, [], LOCAL_ALLOWED, now.date(), now)
    assert applied == set() and any(reason == 'evidence_expired' for reason, _ in notes)
    assert slots == []
    assert '15000' in (stage / 'saunas.csv').read_text()


# --- end-to-end blocked/replay via the ops harness --------------------------

def test_no_consent_row_blocks_auto_publish(ops):
    activate(ops)
    request = batch(ops, 17000)
    consent = rm.read_json(ops[2].root / 'consent.json')
    consent['venues'] = [row for row in consent['venues'] if row['decision'] != 'allowed']
    rm.atomic_json(ops[2].root / 'consent.json', consent)
    before = baseline(ops)
    result = run(ops)
    assert result.returncode == 0, result.stderr
    assert calls(ops).count('deploy') == 0 and baseline(ops) == before
    assert '15000' in (ops[0] / 'saunas.csv').read_text()
    assert {row['status'] for row in receipts(ops, request)} == {'no_change'}


def test_valid_change_once_and_duplicate_replay_adds_zero(ops):
    activate(ops)
    request = batch(ops, 17000)
    assert run(ops).returncode == 0
    assert calls(ops).count('deploy') == 1
    assert '17000' in (ops[0] / 'saunas.csv').read_text()
    before = baseline(ops)
    assert run(ops, '--request', request['request_id']).returncode == 0
    assert calls(ops).count('deploy') == 1 and baseline(ops) == before
    ledger_changes = rm.read_json(ops[2].root / 'ledger.json')['changes']
    assert set(ledger_changes) == set(request['change_ids'])
    assert all(row['disposition'] == 'deployed' for row in ledger_changes.values())
