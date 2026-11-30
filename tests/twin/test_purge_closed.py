import json
import sqlite3
from contextlib import closing

import pytest

from hanset_twin.cli import main
from hanset_twin.daemon import ProcessLock
from hanset_twin.store import connect

AT = '2026-11-30T00:00:00+09:00'
REASONS = ['--reason', 'not_a_venue', '--reason', 'not_applicable']
COUNTS = {
    'reasons': ['not_a_venue', 'not_applicable'],
    'facts_deleted': 2,
    'by_reason': {'not_a_venue': 1, 'not_applicable': 1},
    'corrections_deleted': 3,
    'conflicts_deleted': 1,
    'conflicts_updated': 1,
}


def add_fact(db, fact_id, reason=None, *, closed=False, superseded_by=None):
    db.execute('''INSERT INTO facts(fact_id, entity_id, attribute, slot_key, value_hash, status,
                  source_type, evidence_locator, origin_ref, collected_at, effective_from,
                  effective_to, superseded_by, closed_reason, rights, created_at)
                  VALUES (?, 'branch', 'hours', ?, 'hash', 'unverified', 'none', '{"test":true}',
                  'fixture', ?, ?, ?, ?, ?, 'none', ?)''',
               (fact_id, fact_id, AT, AT, AT if closed else None, superseded_by, reason, AT))


def add_conflict(db, conflict_id, state, ids):
    db.execute("INSERT INTO conflicts VALUES (?, 'branch', 'hours', ?, 'test', ?, ?, ?)",
               (conflict_id, json.dumps(ids), state, AT, AT))


@pytest.fixture
def twin(tmp_path):
    directory = tmp_path / 'twin'
    with closing(connect(directory / 'twin.sqlite3')) as db:
        db.execute("INSERT INTO entities(entity_id, entity_type, created_at, origin) VALUES ('branch', 'branch', ?, 'active_store')", (AT,))
        add_fact(db, 'target-venue', 'not_a_venue', closed=True)
        add_fact(db, 'target-sauna', 'not_applicable', closed=True, superseded_by='target-venue')
        add_fact(db, 'open', 'not_a_venue')
        add_fact(db, 'other-closed', 'evidence_removed', closed=True)
        add_fact(db, 'no-reason', closed=True)
        db.executemany("INSERT INTO corrections VALUES (?, 'branch', 'hours', ?, ?, 'evidence_removed', ?)", [
            ('old-target', 'target-venue', None, AT),
            ('new-target', 'other-closed', 'target-sauna', AT),
            ('both-targets', 'target-sauna', 'target-venue', AT),
            ('keep', 'other-closed', 'open', AT),
        ])
        add_conflict(db, 'all-targets', 'resolved', ['target-venue', 'target-sauna'])
        add_conflict(db, 'mixed', 'obsolete', ['other-closed', 'target-venue', 'open', 'target-venue'])
        add_conflict(db, 'unrelated', 'open', ['other-closed', 'open'])
        yield db, directory


def args(directory, *options):
    return ['--twin-dir', str(directory), 'purge-closed', *options]


def test_dry_run_makes_no_changes(twin, capsys):
    db, directory = twin
    # A normal connection would run the pending migration before producing counts.
    db.execute("DELETE FROM schema_version WHERE version = '0002_official_snippets.sql'")
    before = list(db.iterdump())
    assert main(args(directory, *REASONS)) == 0
    assert json.loads(capsys.readouterr().out) == {'applied': False, **COUNTS}
    assert list(db.iterdump()) == before


def test_apply_purges_only_targets_and_restores_original_trigger(twin, capsys):
    db, directory = twin
    db.execute('DROP TRIGGER facts_no_delete')
    db.execute("""CREATE TRIGGER facts_no_delete BEFORE DELETE ON facts
                  BEGIN SELECT RAISE(ABORT, 'fixture facts are protected'); END""")
    trigger_query = "SELECT sql FROM sqlite_master WHERE name = 'facts_no_delete'"
    original_trigger = db.execute(trigger_query).fetchone()[0]
    survivors = db.execute("SELECT * FROM facts WHERE fact_id NOT LIKE 'target-%' ORDER BY fact_id").fetchall()
    db.execute("INSERT INTO quality_issues VALUES ('historic', 'stale_90d', 'target-sauna', NULL, 'resolved', ?)", (AT,))

    assert main(args(directory, *REASONS, '--apply')) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {'applied': True, **COUNTS}
    assert db.execute('SELECT * FROM facts ORDER BY fact_id').fetchall() == survivors
    assert db.execute('SELECT entity_id FROM entities').fetchone()[0] == 'branch'
    assert db.execute('SELECT correction_id FROM corrections').fetchone()[0] == 'keep'
    assert {row['conflict_id']: json.loads(row['fact_ids']) for row in db.execute('SELECT * FROM conflicts')} == {
        'mixed': ['other-closed', 'open'], 'unrelated': ['other-closed', 'open'],
    }
    assert db.execute("SELECT ref FROM quality_issues WHERE issue_id = 'historic'").fetchone()[0] == 'target-sauna'
    assert json.loads(db.execute('SELECT stats FROM daemon_runs').fetchone()[0]) == {'command': 'purge-closed', **result}
    assert db.execute('SELECT * FROM service_views').fetchall() == []
    assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    assert db.execute(trigger_query).fetchone()[0] == original_trigger
    with pytest.raises(sqlite3.IntegrityError, match='fixture facts are protected'):
        db.execute("DELETE FROM facts WHERE fact_id = 'open'")


def test_can_apply_only_one_reason(twin, capsys):
    db, directory = twin
    assert main(args(directory, '--reason', 'not_applicable', '--apply')) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['by_reason'] == {'not_applicable': 1}
    assert {row[0] for row in db.execute('SELECT fact_id FROM facts')} == {
        'target-venue', 'open', 'other-closed', 'no-reason',
    }


def assert_purge_aborts(db, directory, capsys, message):
    before = list(db.iterdump())
    assert main(args(directory, *REASONS, '--apply')) == 1
    error = json.loads(capsys.readouterr().out)
    assert error['applied'] is False and message in error['error']
    assert list(db.iterdump()) == before


def test_aborts_on_surviving_superseded_by_reference(twin, capsys):
    db, directory = twin
    add_fact(db, 'referrer', 'value_change', closed=False, superseded_by='target-venue')
    assert_purge_aborts(db, directory, capsys, 'superseded_by reference (referrer)')


def test_aborts_on_open_conflict(twin, capsys):
    db, directory = twin
    add_conflict(db, 'open-conflict', 'open', ['open', 'target-venue'])
    assert_purge_aborts(db, directory, capsys, 'open conflict references a target fact (open-conflict)')


@pytest.mark.parametrize(('ref', 'details'), [
    ('target-venue', '{}'), ('conflict', '{"fact_ids":["target-sauna"]}'),
])
def test_aborts_on_open_review_queue(twin, capsys, ref, details):
    db, directory = twin
    db.execute("INSERT INTO review_queue VALUES ('review', 'test', ?, ?, 'open', ?)", (ref, details, AT))
    assert_purge_aborts(db, directory, capsys, 'open review_queue row references a target fact (review)')


def test_aborts_on_open_quality_issue(twin, capsys):
    db, directory = twin
    db.execute("INSERT INTO quality_issues VALUES ('issue', 'stale_90d', 'target-sauna', NULL, 'open', ?)", (AT,))
    assert_purge_aborts(db, directory, capsys, 'open quality_issues row references a target fact (issue)')


def test_aborts_while_daemon_lock_is_held(twin, capsys):
    db, directory = twin
    with ProcessLock(directory / 'daemon.lock'):
        assert_purge_aborts(db, directory, capsys, 'twin daemon already running')


def test_rolls_back_relationship_deletions_and_trigger_on_failure(twin, capsys):
    db, directory = twin
    db.execute("""CREATE TRIGGER fixture_delete_failure BEFORE DELETE ON facts
                  BEGIN SELECT RAISE(ABORT, 'fixture failure'); END""")
    assert_purge_aborts(db, directory, capsys, 'fixture failure')


def test_disallowed_reason_is_rejected(twin, capsys):
    db, directory = twin
    before = list(db.iterdump())
    with pytest.raises(SystemExit) as exc:
        main(args(directory, *REASONS, '--reason', 'evidence_removed', '--apply'))
    assert exc.value.code == 2
    assert "invalid choice: 'evidence_removed'" in capsys.readouterr().err
    assert list(db.iterdump()) == before


def test_closed_predecessor_chain_is_purged_with_target(twin, capsys):
    db, directory = twin
    add_fact(db, 'history', 'value_change', closed=True, superseded_by='target-venue')
    add_fact(db, 'older-history', 'evidence_found', closed=True, superseded_by='history')
    assert main(args(directory, *REASONS, '--apply')) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['by_reason']['predecessor_of_target'] == 2 and result['facts_deleted'] == 4
    left = {r[0] for r in db.execute('SELECT fact_id FROM facts')}
    assert left == {'open', 'other-closed', 'no-reason'}
