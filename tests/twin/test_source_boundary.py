"""Previously resolved, raw-less evidence must not survive a source veto."""
import json

from hanset_twin import stages
from tests.twin.test_twin import URL, env, hours_facts


def test_legacy_link_rechecked_without_blob(env):
    active, db, run, csv = env
    active.venue('alpha::', 'Sauna Alpha', URL)
    raw = active.doc(URL, '2026-10-01T09:00:00+09:00', [
        ('hours', {'hours': '06:00-22:00'}, 'fact', '운영시간 06:00-22:00')], 'alpha::')
    assert run()[1] == 'ok'
    fact, = hours_facts(db)
    assert fact['effective_to'] is None
    locator = json.dumps({'validation': {'version': 1, 'reason': None, 'evidence_hash': 'a' * 64}})
    with active.db, db:
        active.db.execute('UPDATE raw_documents SET blob_path=NULL, parent_url=? WHERE raw_id=?',
                          ('https://venue.test/athletes/fixture', raw))
        active.db.execute('UPDATE observations SET locator=?', (locator,))
        db.execute('UPDATE candidates SET locator=?', (locator,))
    ctx = stages.Ctx(db, active.db, csv_path=csv, run_id='offline')
    for _ in range(2):
        stages.entity_resolution(ctx, None)
        assert not db.execute('SELECT 1 FROM candidates WHERE branch_id IS NOT NULL').fetchone()
        assert not db.execute('SELECT 1 FROM candidate_branches WHERE branch_id IS NOT NULL').fetchone()
    old, = hours_facts(db)
    assert old['closed_reason'] == 'evidence_removed' and old['last_confirmed_at'] == fact['last_confirmed_at']
    assert db.execute("SELECT count(*) FROM corrections WHERE kind='evidence_removed'").fetchone()[0] == 1
    assert run()[1] == 'ok'
    assert not [r for r in hours_facts(db) if not r['effective_to']]
    with active.db:
        active.db.execute('UPDATE raw_documents SET parent_url=NULL WHERE raw_id=?', (raw,))
    stages.reextract(ctx)
    assert db.execute('SELECT count(*) FROM source_holds').fetchone()[0] == 1
    assert not [r for r in hours_facts(db) if not r['effective_to']]


def test_rawless_v1_shared_property_cannot_be_reaffirmed_by_reextract(env):
    from hanset_active.extract.validation import eligible_fact

    active, db, run, csv = env
    active.venue('alpha::', 'Sauna Alpha', URL)
    active.doc(URL, '2026-10-01T09:00:00+09:00', [
        ('hours', {'hours': '06:00-22:00'}, 'fact', '운영시간 06:00-22:00')], 'alpha::')
    assert run()[1] == 'ok'
    original, = hours_facts(db)
    locator = json.dumps({'validation': {'version': 1, 'reason': None, 'evidence_hash': 'b' * 64}})
    with active.db, db:
        active.db.execute('UPDATE raw_documents SET blob_path=NULL')
        active.db.execute('UPDATE observations SET locator=?', (locator,))
        db.execute('UPDATE candidates SET locator=?', (locator,))
    obs = active.db.execute('SELECT * FROM observations').fetchone()
    assert eligible_fact(active.db, obs)
    ctx = stages.Ctx(db, active.db, csv_path=csv, run_id='offline')
    stages.entity_resolution(ctx, None)
    assert db.execute("SELECT count(*) FROM source_checks").fetchone()[0]
    assert hours_facts(db)[0]['effective_to'] is None
    active.venue('other::', 'Sauna South', URL)
    assert not eligible_fact(active.db, obs)
    ctx = stages.Ctx(db, active.db, csv_path=csv, run_id='offline')
    stages.entity_resolution(ctx, None)
    assert db.execute("SELECT verdict FROM candidates").fetchone()[0] == 'rejected'
    assert hours_facts(db)[0]['effective_to']
    stages.reextract(ctx)
    stages.reextract(ctx)
    closed, = hours_facts(db)
    assert closed['effective_to'] and closed['last_confirmed_at'] == original['last_confirmed_at']
    assert db.execute('SELECT count(*) FROM source_holds').fetchone()[0] == 1


def test_existing_identity_cannot_merge_foreign_location(env):
    from tests.twin.test_twin import CSV_HEAD
    active, db, run, csv = env
    csv.write_text(CSV_HEAD + 'Chain Sauna,,hotel sauna,Seoul,,https://chain.example/clubs/seoul,,,,https://chain.example/clubs/seoul,,2026-10-01,,,,,,\n')
    active.venue('domestic', 'Chain Sauna', 'https://chain.example/clubs/seoul')
    active.venue('foreign', 'Chain Sauna', 'https://chain.example/clubs/tokyo')
    assert run()[1] == 'ok'
    branches = dict(db.execute('SELECT subject_ref,branch_id FROM candidate_branches'))
    assert branches['active:domestic'] == branches['csv:Chain Sauna']
    assert not branches.get('active:foreign')
    with active.db:
        active.db.execute("UPDATE venues SET city='Tokyo' WHERE venue_key='domestic'")
    assert run()[1] == 'ok'
    assert not db.execute("SELECT 1 FROM candidate_branches WHERE origin='active_store' AND branch_id IS NOT NULL").fetchone()
    assert db.execute("SELECT count(*) FROM candidate_branches WHERE origin='verified_csv' AND branch_id IS NOT NULL").fetchone()[0] == 1


def test_verified_source_rechecked_when_second_branch_claims_same_url(env):
    """A previously accepted source must be rechecked when ownership changes: a
    second branch claiming the same URL in a different city cannot keep the old
    cached verdict."""
    active, db, run, _ = env
    shared = 'https://chain.example/clubs/gangnam'
    active.venue('first::', 'Chain Sauna', shared)
    with active.db:
        active.db.execute("UPDATE venues SET city='서울' WHERE venue_key='first::'")
    # First cycle: a single owned branch verifies and opens a fact.
    active.doc(shared, '2026-10-01T09:00:00+09:00', [
        ('hours', {'hours': '06:00-22:00'}, 'fact', '운영시간 06:00-22:00')], 'first::')
    assert run()[1] == 'ok'
    assert db.execute("SELECT verdict FROM candidates").fetchone()[0] == 'accepted'
    fact, = hours_facts(db)
    assert fact['effective_to'] is None
    # Second cycle: a second branch claims the exact same URL from another city.
    active.venue('second::', 'Chain Sauna', shared)
    with active.db:
        active.db.execute("UPDATE venues SET city='부산' WHERE venue_key='second::'")
    assert run()[1] == 'ok'
    assert db.execute("SELECT count(*) FROM candidates WHERE verdict='accepted'").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM source_holds").fetchone()[0] >= 1
    assert not [r for r in hours_facts(db) if not r['effective_to']]
