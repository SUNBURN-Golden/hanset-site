"""First-evidence review proposals: read-only, idempotent, de-identified."""
from contextlib import closing
from datetime import timedelta
import json
import sqlite3

import pytest

from hanset_active.collect import first_evidence
from hanset_active.collect.store import connect as collector

from tests.active_bot.test_collect_changes import TARGET, URL, observe
from tests.active_bot.test_collect_published_gaps import (
    NOW, TODAY, _branch, _files, _held_observation, _json, _map, _record, _stores,
    PAIR, public, workspace,
)


def _proposal(proposals, status=None, reason=None, slug=None):
    return next(p for p in proposals
                if (status is None or p['status'] == status)
                and (reason is None or p['reason'] == reason)
                and (slug is None or p['site_slug'] == slug))


def test_first_fill_general_scope_produces_one_en_ko_proposal(public):
    other = _branch(2)
    _stores(public, TARGET, other)
    _map(public, (TARGET, 'sample'), (other, 'fixture'))
    with closing(collector(public.data_dir)) as db:
        observe(db, field='hours', value={'hours': '09:00-18:00'})
        # An hours-only observation grounds one hours baseline, no price
        # baseline, and never a change event.
        assert db.execute("SELECT count(*) FROM web_change_baselines WHERE field='price_day_pass'").fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM web_change_events').fetchone()[0] == 0
    proposals, counts, inputs = first_evidence.records(public, NOW)
    assert counts['first_fill'] == 1 and sum(counts.values()) == 1
    assert inputs['policy'] == 'default'
    proposal = proposals[0]
    assert proposal['site_slug'] == 'sample'
    assert proposal['field'] == 'hours' and proposal['collector_field'] == 'hours'
    assert proposal['status'] == 'first_fill' and proposal['reason'] is None
    assert proposal['before'] is None and proposal['conditions'] == {}
    assert proposal['after']['en'] == {'label': 'Hours', 'value': '09:00–18:00'}
    assert proposal['after']['ko'] == {'label': '운영시간', 'value': '09:00–18:00'}
    assert set(proposal['affected_pages']) == {'/finder/sample/', '/ko/finder/sample/', '/finder/', '/ko/finder/'}
    assert proposal['evidence'] == {'source_url': URL, 'checked_on': '2026-11-01'}
    assert proposal['auto_publish_to_site'] is False and proposal['rights'] == 'internal_review_only'
    assert len(proposal['stable_id']) == 64 and len(proposal['venue_ref']) == 64
    # Replaying the same input is one item: no new proposal, same stable ids.
    again, counts2, _ = first_evidence.records(public, NOW)
    assert [p['stable_id'] for p in again] == [p['stable_id'] for p in proposals]
    assert counts2 == counts
    with closing(collector(public.data_dir)) as db:
        assert db.execute('SELECT count(*) FROM web_change_events').fetchone()[0] == 0


@pytest.mark.parametrize('qualifiers,reason', [
    ({'scope': 'weekday'}, 'scope=weekday'),
    ({'scope': 'weekend'}, 'scope=weekend'),
    ({'audience': 'child'}, 'audience'),
    ({'audience': 'guest'}, 'audience'),
    ({'facility': 'pool'}, 'facility'),
    ({'duration_hours': 3}, 'duration_hours'),
    ({'ticket': 'drop_in'}, 'ticket=drop_in'),
])
def test_unsupported_price_scope_reasons(public, qualifiers, reason):
    _stores(public, TARGET, _branch(2))
    _map(public, (TARGET, 'fixture'), (_branch(2), 'sample'))
    value = {'amount': 18000, 'ticket': 'day_pass', **qualifiers}
    with closing(collector(public.data_dir)) as db:
        observe(db, field='price_day_pass', value=value)
    proposals, counts, _ = first_evidence.records(public, NOW)
    assert counts['unsupported_scope'] == 1
    proposal = _proposal(proposals, status='unsupported_scope')
    assert proposal['reason'] == reason and proposal['site_slug'] == 'fixture'
    assert proposal['after'] is None and proposal['before'] is None


@pytest.mark.parametrize('qualifiers,reason', [
    ({'scope': 'weekday'}, 'scope=weekday'),
    ({'facility': 'pool'}, 'facility'),
])
def test_unsupported_hours_scope_reasons(public, qualifiers, reason):
    _stores(public, TARGET, _branch(2))
    _map(public, (TARGET, 'fixture'), (_branch(2), 'sample'))
    value = {'hours': '09:00-18:00', **qualifiers}
    with closing(collector(public.data_dir)) as db:
        observe(db, field='hours', value=value)
    proposals, counts, _ = first_evidence.records(public, NOW)
    assert counts['unsupported_scope'] == 1
    proposal = _proposal(proposals, status='unsupported_scope')
    assert proposal['reason'] == reason and proposal['site_slug'] == 'fixture'
    assert proposal['after'] is None


def test_mixed_price_notes_is_unsupported_scope(public):
    _stores(public, TARGET, _branch(2))
    _map(public, (TARGET, 'fixture'), (_branch(2), 'sample'))
    site = first_evidence._builder()
    path = site.ROOT / 'content/venues_en.json'
    en = json.loads(path.read_bytes())
    en['fixture']['tips'] = ['Group session ₩100,000']
    _json(path, en)
    with closing(collector(public.data_dir)) as db:
        observe(db, field='price_day_pass', value={'amount': 18000, 'ticket': 'day_pass'})
    proposals, counts, _ = first_evidence.records(public, NOW)
    assert counts['unsupported_scope'] == 1
    proposal = _proposal(proposals, status='unsupported_scope')
    assert proposal['reason'] == 'price_notes' and proposal['site_slug'] == 'fixture'


def test_condition_conflict_source_conflict(public):
    _stores(public, PAIR, _branch(2))
    _map(public, (PAIR, 'sample'), (_branch(2), 'fixture'))
    with closing(collector(public.data_dir)) as db:
        _record(db, PAIR, URL, detected=True)
        _record(db, PAIR, URL + '/fees', amount=21000, detected=True)
    proposals, counts, _ = first_evidence.records(public, NOW)
    assert counts['conflict'] == 1
    proposal = _proposal(proposals, status='conflict')
    assert proposal['reason'] == 'source_conflict' and proposal['site_slug'] == 'sample'
    assert proposal['after'] is None and proposal['before'] is None
    assert proposal['conditions'] == {'scope': 'unspecified', 'ticket': 'day_pass'}


def test_condition_conflict_held_evidence(public):
    _stores(public, PAIR, _branch(2))
    _map(public, (PAIR, 'sample'), (_branch(2), 'fixture'))
    with closing(collector(public.data_dir)) as db:
        _record(db, PAIR, URL, detected=True)
        _held_observation(db, field='price_day_pass', reason='unsafe_evidence')
    proposals, counts, _ = first_evidence.records(public, NOW)
    assert counts['conflict'] == 1
    proposal = _proposal(proposals, status='conflict')
    assert proposal['reason'] == 'unsafe_evidence'


@pytest.mark.parametrize('mode', ['corrected', 'revoked'])
def test_initial_evidence_corrected_or_revoked_yields_zero(public, mode):
    other = _branch(2)
    _stores(public, TARGET, other)
    _map(public, (TARGET, 'sample'), (other, 'fixture'))
    with closing(collector(public.data_dir)) as db:
        observe(db, field='hours', value={'hours': '09:00-18:00'})
        if mode == 'corrected':
            # A later A→B observation produces a change event and a last_event_id.
            observe(db, field='hours', value={'hours': '10:00-18:00'}, day=2)
    if mode == 'revoked':
        # Authorization revoked: the target's official URL changes, so the old
        # baseline's source is no longer authorized and no proposal survives.
        from tests.active_bot.test_collect_plan import save_targets
        save_targets(public.data_dir / 'web_targets.json',
                     [{**TARGET, 'urls': ['https://venue.example/prices']}, other])
    proposals, counts, _ = first_evidence.records(public, NOW)
    assert proposals == [] and sum(counts.values()) == 0
    # A date-only replay also yields zero.
    assert first_evidence.records(public, NOW + timedelta(days=1))[0] == []


@pytest.mark.parametrize('amount,status,before,after', [
    (18000, 'same_value', '₩18,000', '₩18,000'),
    (20000, 'changed', '₩18,000', '₩20,000'),
])
def test_existing_value_same_and_changed(public, amount, status, before, after):
    _stores(public, TARGET, _branch(2))
    _map(public, (TARGET, 'fixture'), (_branch(2), 'sample'))
    # regular_slot must receive the raw EN record, not the built venue dict
    # (see test_scope_and_raw_slot_comparison). The built venue returns None.
    site = first_evidence._builder()
    built = next(v for v in site.load(TODAY)[0] if v['slug'] == 'fixture')
    assert first_evidence._projection().regular_slot(
        'price_day_pass', {'ticket': 'day_pass'}, built['c'], built) is None
    with closing(collector(public.data_dir)) as db:
        observe(db, field='price_day_pass', value={'amount': amount, 'ticket': 'day_pass'})
    proposals, counts, _ = first_evidence.records(public, NOW)
    assert counts[status] == 1
    proposal = _proposal(proposals, status=status)
    assert proposal['site_slug'] == 'fixture'
    assert proposal['before']['en'] == {'label': 'Price', 'value': before}
    assert proposal['after']['en'] == {'label': 'Price', 'value': after}
    assert proposal['before']['ko'] == {'label': '요금', 'value': before}
    assert proposal['after']['ko'] == {'label': '요금', 'value': after}


def test_unmapped_published_slug_is_new_venue_review(public):
    _stores(public, TARGET)
    proposals, counts, _ = first_evidence.records(public, NOW)
    assert counts['new_venue_review'] == 1
    proposal = _proposal(proposals, status='new_venue_review')
    assert proposal['reason'] == 'unmapped'
    assert proposal['site_slug'] is None and proposal['field'] is None
    assert proposal['collector_field'] is None and proposal['after'] is None


def test_duplicate_mapping_is_new_venue_review(public):
    other = _branch(2)
    _stores(public, TARGET, other)
    _map(public, (TARGET, 'sample'), (other, 'sample'))
    proposals, counts, _ = first_evidence.records(public, NOW)
    proposal = _proposal(proposals, status='new_venue_review', reason='duplicate_mapping')
    assert counts['new_venue_review'] >= 1
    assert proposal['site_slug'] is None and proposal['field'] is None


def test_duplicate_twin_branch_is_new_venue_review(public):
    other = _branch(2)
    _stores(public, TARGET, other)
    _map(public, (TARGET, 'sample'), (other, 'fixture'))
    with closing(sqlite3.connect(public.twin_dir / 'twin.sqlite3')) as db, db:
        db.execute("INSERT INTO entities VALUES ('shared','branch')")
        db.executemany("INSERT INTO candidate_branches VALUES (?,'shared')",
                       [('active:' + t['venue_key'],) for t in (TARGET, other)])
    proposals, counts, _ = first_evidence.records(public, NOW)
    rows = [p for p in proposals if p['status'] == 'new_venue_review' and p['reason'] == 'duplicate_twin_branch']
    assert len(rows) == 2 and counts['new_venue_review'] == 2
    assert all(p['site_slug'] is None and p['field'] is None for p in rows)


def test_identity_conflict_is_new_venue_review(public):
    # Same venue_key under two venue_ids (same name, different region/branch)
    # is an identity conflict, never linked to either published slug.
    other = _branch(2)
    _stores(public, TARGET, other)
    _map(public, (TARGET, 'sample'), ({**other, 'venue_key': TARGET['venue_key']}, 'fixture'))
    proposals, counts, _ = first_evidence.records(public, NOW)
    rows = [p for p in proposals
            if p['status'] == 'new_venue_review' and p['reason'] == 'identity_conflict']
    assert len(rows) == 2 and counts['new_venue_review'] == 2
    assert all(p['site_slug'] is None and p['field'] is None and p['after'] is None
               for p in rows)


def test_mapped_key_absent_from_authorization_is_not_targeted(public):
    # A mapped key absent from the current authorization inventory is
    # new_venue_review/not_targeted, never linked to the published slug.
    other = _branch(2)
    _stores(public, TARGET)
    _map(public, (TARGET, 'sample'), (other, 'fixture'))
    proposals, counts, _ = first_evidence.records(public, NOW)
    rows = [p for p in proposals
            if p['status'] == 'new_venue_review' and p['reason'] == 'not_targeted']
    assert len(rows) == 1 and counts['new_venue_review'] == 1
    assert rows[0]['site_slug'] is None and rows[0]['field'] is None and rows[0]['after'] is None


def test_query_only_branch_is_never_authorized(public):
    # POLICY_AUDIT.md:31 — a branch distinguished only by a query string is held.
    # OfficialReview._canonical/_safe_url rejects any source URL with a query.
    from hanset_active.collect.official_review import _canonical
    query_url = URL + '?branch=2'
    assert _canonical(query_url) is None and _canonical(URL) is not None
    q = {**TARGET, 'venue_id': 'branch-q', 'venue_key': 'query-branch',
         'urls': [query_url], 'domains': {'venue.example'}}
    _stores(public, TARGET, q)
    _map(public, (TARGET, 'sample'), (q, 'fixture'))
    with closing(collector(public.data_dir)) as db:
        observe(db, field='hours', value={'hours': '09:00-18:00'}, target=q, url=query_url)
    proposals, counts, _ = first_evidence.records(public, NOW)
    # The query-only branch is never approved, so no proposal links a slug.
    assert all(p['site_slug'] != 'fixture' for p in proposals)
    assert sum(counts.values()) == 0


def test_naive_observed_at_is_skipped_not_crashed(public):
    other = _branch(2)
    _stores(public, TARGET, other)
    _map(public, (TARGET, 'sample'), (other, 'fixture'))
    with closing(collector(public.data_dir)) as db:
        observe(db, field='hours', value={'hours': '09:00-18:00'})
        # A naive timestamp (no timezone) is skipped like the gaps `_coverage`
        # first-evidence gate, never crashed on by .astimezone(KST).
        db.execute("UPDATE web_change_baselines SET observed_at='2026-11-01T04:15:00'")
        db.commit()
    proposals, counts, _ = first_evidence.records(public, NOW)
    assert proposals == [] and sum(counts.values()) == 0


def test_readonly_hash_invariance_and_no_leak(public, monkeypatch, capsys):
    from hanset_active.cli import main
    other = _branch(2)
    _stores(public, TARGET, other)
    _map(public, (TARGET, 'sample'), (other, 'fixture'))
    with closing(collector(public.data_dir)) as db:
        observe(db, field='hours', value={'hours': '09:00-18:00'})

    before = _files(public.data_dir.parent)
    proposals, counts, _ = first_evidence.records(public, NOW)
    assert _files(public.data_dir.parent) == before
    assert not (public.data_dir / first_evidence.ARTIFACT_NAME).exists()

    # The private records carry URL and value, but never a raw quote, contact,
    # venue name or venue key.
    blob = json.dumps(proposals, ensure_ascii=False)
    assert URL in blob and 'venue.example' in blob and '09:00–18:00' in blob
    assert 'Example Sauna' not in blob and TARGET['venue_key'] not in blob
    assert 'quote' not in blob and '@' not in blob

    # stdout stays de-identified; no file is written without --out.
    monkeypatch.setenv('HANSET_IG_DIR', str(public.data_dir))
    monkeypatch.setenv('HANSET_TWIN_DIR', str(public.twin_dir))
    monkeypatch.setattr(first_evidence, 'kst_now', lambda: NOW)
    before = _files(public.data_dir.parent)
    assert main(['--data-dir', str(public.active_dir), 'collect', 'first-evidence', '--json']) == 0
    out = capsys.readouterr().out
    assert _files(public.data_dir.parent) == before
    result = json.loads(out)
    assert result['state'] == 'ok' and result['counts']['first_fill'] == 1
    assert result['auto_publish_to_site'] is False
    for term in (URL, TARGET['venue_key'], 'https://', '09:00', 'venue.example', 'Example Sauna'):
        assert term not in out
    assert not (public.data_dir / first_evidence.ARTIFACT_NAME).exists()

    # unsupported_scope reason tokens (e.g. scope=weekday) may leave stdout, but
    # the fact value (18,000), URL, venue key/name and https:// never do.
    with closing(collector(public.data_dir)) as db:
        observe(db, field='price_day_pass',
                value={'amount': 18000, 'ticket': 'day_pass', 'scope': 'weekday'})
    assert main(['--data-dir', str(public.active_dir), 'collect', 'first-evidence', '--json']) == 0
    out = capsys.readouterr().out
    result = json.loads(out)
    assert result['counts']['unsupported_scope'] == 1
    assert 'scope=weekday' in out
    for term in (URL, TARGET['venue_key'], 'https://', '18,000', '18000', 'venue.example', 'Example Sauna'):
        assert term not in out
    assert not (public.data_dir / first_evidence.ARTIFACT_NAME).exists()

    # --out records the private artifact with URL and value, but no raw
    # quote/contact/venue name/venue key.
    first_evidence.write_review(public, proposals, TODAY.isoformat())
    artifact = json.loads((public.data_dir / first_evidence.ARTIFACT_NAME).read_text())
    assert artifact['schema_version'] == 1 and artifact['day'] == TODAY.isoformat()
    assert artifact['auto_publish_to_site'] is False
    saved = json.dumps(artifact, ensure_ascii=False)
    assert URL in saved and '09:00–18:00' in saved
    assert 'Example Sauna' not in saved and TARGET['venue_key'] not in saved
    assert 'quote' not in saved and '@' not in saved
    # Idempotent: re-writing merges by stable_id and adds no new entries.
    first_evidence.write_review(public, proposals, TODAY.isoformat())
    again = json.loads((public.data_dir / first_evidence.ARTIFACT_NAME).read_text())
    assert len(again['proposals']) == len(artifact['proposals'])
