from datetime import date
from pathlib import Path
import sqlite3

import pytest

from hanset_twin import maintenance, ontology, stages, store
from hanset_twin.daemon import AlreadyRunning, ProcessLock
from hanset_twin.query import branch_view, slot
from hanset_twin.report import summary

AT = '2026-10-01T00:00:00+09:00'


@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / 'twin.sqlite3'
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('CREATE TABLE schema_version(version TEXT PRIMARY KEY, applied_at TEXT)')
    for name in ('0001_twin.sql', '0002_official_snippets.sql'):
        db.executescript((Path(store.__file__).parent / 'migrations' / name).read_text())
        db.execute('INSERT INTO schema_version VALUES (?,?)', (name, AT))
    shared = ontology.ensure_entity(db, 'venue', None, 'brand:example-ota.com')
    orphan = ontology.ensure_entity(db, 'venue', None, 'brand:gym.example')
    official = ontology.ensure_entity(db, 'venue', None, 'brand:example.co.kr')
    for key, name, parent, origin in (
            ('csv', 'Example Sauna', shared, 'verified_csv'),
            ('directory', 'Example Spa', shared, 'active_store'),
            ('gym', 'CrossFit Example', orphan, 'active_store'),
            ('official', 'Example Baths', official, 'active_store')):
        bid = ontology.ensure_entity(db, 'branch', parent, 'branch', name=name,
                                     qualifiers={'key': key}, origin=origin)
        db.execute("INSERT INTO service_views VALUES (?, '{}', ?)", (bid, AT))
        db.execute("INSERT INTO candidate_branches(subject_ref,name,origin,branch_id) VALUES (?,?,?,?)",
                   (key, name, origin, bid))
        subject = bid
        if key == 'gym':
            db.execute("INSERT INTO quality_issues VALUES ('legacy','non_sauna_branch_suspect',?,'','open',?)", (bid, AT))
            subject = ontology.ensure_entity(db, 'facility', bid, 'sauna')
            deep = ontology.ensure_entity(db, 'program', subject, 'program')
            ontology.ensure_placeholder(db, deep, 'listing', '2099-01-01T00:00:00+09:00')
        for day, value in enumerate([1, 2], 1):
            ontology.apply_snapshot(db, subject, 'temperature_c', 'https://spa.example.co.kr', [{
                'value': value, 'status': 'fact', 'source_type': 'own_site', 'quote': 'Example',
                'locator': {'section': 1}, 'origin_ref': key, 'collected_at': AT,
            }], at=AT.replace('01T', f'0{day}T'))
    db.close()
    return path


def test_backed_up_migration_preserves_history_and_effective_parents(legacy):
    with pytest.raises(ValueError, match='entity-hygiene'):
        store.connect(legacy)
    preview = maintenance.entity_hygiene(legacy)
    assert not preview['applied'] and not list(legacy.parent.glob('*.backup-*'))
    result = maintenance.entity_hygiene(legacy, apply=True)
    assert result['after'] == preview['after']
    assert result['changes']['closed_periods'] == 2
    assert result['before']['non_sauna_branch_suspect'] == 1
    assert result['after']['non_sauna_branch_suspect'] == 0
    assert result['after']['brand_venues'] == 1
    assert result['after']['branches'] == result['after']['service_views'] == 3
    assert result['after']['cached_views'] == 4
    backup = sqlite3.connect(result['backup'])
    assert backup.execute("SELECT type FROM sqlite_master WHERE name='service_views'").fetchone()[0] == 'table'
    assert backup.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    db = store.connect(legacy)
    assert not db.execute('PRAGMA foreign_key_check').fetchall()
    assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    for row in backup.execute('SELECT * FROM facts WHERE effective_to IS NOT NULL'):
        assert tuple(db.execute('SELECT * FROM facts WHERE fact_id=?', (row[0],)).fetchone()) == row
    assert db.execute("SELECT count(*) FROM eligible_entities WHERE entity_type='branch' AND parent_id IS NULL").fetchone()[0] == 2
    assert db.execute("SELECT count(*) FROM entities WHERE entity_type='branch' AND parent_id IS NULL").fetchone()[0] == 0
    gym = db.execute("SELECT branch_id FROM candidate_branches WHERE subject_ref='gym'").fetchone()[0]
    assert branch_view(db, gym) is None
    assert slot(db, gym, 'facility', 'sauna', 'temperature_c')['state'] == 'unverified'
    assert slot(db, gym, 'facility', 'sauna', 'temperature_c', at=AT)['state'] == 'known'
    assert summary(db, date.today())['facts_by_status_open'] == {'fact': 3}
    assert maintenance.entity_hygiene(legacy, apply=True)['after'] == result['after']
    assert len(list(legacy.parent.glob('*.backup-*'))) == 1


def test_backup_collision_and_rollback(legacy, monkeypatch):
    with ProcessLock(legacy.parent / 'daemon.lock'), pytest.raises(AlreadyRunning):
        maintenance.entity_hygiene(legacy, apply=True)

    def fail(*args):
        raise ValueError('interrupted')

    monkeypatch.setattr(stages, 'quality_check', fail)
    with pytest.raises(ValueError, match='interrupted'):
        maintenance.entity_hygiene(legacy, apply=True)
    db = sqlite3.connect(legacy)
    assert db.execute("SELECT type FROM sqlite_master WHERE name='service_views'").fetchone()[0] == 'table'
    assert db.execute('SELECT count(*) FROM facts WHERE effective_to IS NULL').fetchone()[0] == 5
    with pytest.raises(FileExistsError):
        maintenance.entity_hygiene(legacy, apply=True)


def test_quality_detects_only_active_invalid_domain_brands(tmp_path):
    db = store.connect(':memory:')
    for kind in ('brand:example-ota.com', 'brand:co.id', 'brand:examplespa', 'brand:example.co.kr'):
        ontology.ensure_entity(db, 'venue', None, kind)
    ctx = stages.Ctx(db, None, csv_path=tmp_path, run_id='test')
    stages.quality_check(ctx, None)
    assert {kind for kind, in db.execute("""SELECT kind FROM entities JOIN quality_issues ON entity_id=ref
        WHERE check_id='excluded_domain_brand' AND state='open'""")} == {'brand:example-ota.com', 'brand:co.id'}
