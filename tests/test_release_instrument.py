"""Offline unit tests for the publish instrumentation helpers and record validators.

`release_manifest` never imports the builder at runtime; these tests may import
`build_site` to pin the mirror predicates against the real date semantics.
"""
from datetime import date, timedelta
import fcntl
import json
import os
from pathlib import Path

import pytest

from scripts import auto_publish as publisher
import release_manifest as rm


# ---------------------------------------------------------------------------
# Pure stage helpers in auto_publish
def test_parse_pytest_summary_parses_final_line():
    assert publisher.parse_pytest_summary(b'120 passed, 2 skipped in 4.50s\n') == {
        'collected': None, 'passed': 120, 'failed': None, 'skipped': 2}
    assert publisher.parse_pytest_summary(b'2 failed, 118 passed in 4.50s\n') == {
        'collected': None, 'passed': 118, 'failed': 2, 'skipped': None}
    assert publisher.parse_pytest_summary(b'no tests ran in 0.01s\n') == {
        'collected': None, 'passed': None, 'failed': None, 'skipped': None}
    assert publisher.parse_pytest_summary(b'') == {
        'collected': None, 'passed': None, 'failed': None, 'skipped': None}


def test_python_version_derives_at_runtime():
    import sys
    env = {'PATH': os.environ.get('PATH', os.defpath)}
    version = publisher.python_version(sys.executable, env)
    assert isinstance(version, str) and version.count('.') == 2
    assert publisher.python_version('/nonexistent/python', env) is None


def test_parse_effective_schedule_controlled_lines():
    stdout = (b'EFFECTIVE-SCHEDULE 2027-01-01 seed-spa-a expires "\xec\x9a\x94\xea\xb8\x88"\n'
              b'EFFECTIVE-SCHEDULE 2027-03-01 seed-spa-a starts "\xec\x9a\x94\xea\xb8\x88"\n'
              b'built 12 pages, 1 venues\n')
    entries = publisher.parse_effective_schedule(stdout)
    assert entries == [
        {'change_date': '2027-01-01', 'slug': 'seed-spa-a', 'reason': 'expires', 'key': '요금'},
        {'change_date': '2027-03-01', 'slug': 'seed-spa-a', 'reason': 'starts', 'key': '요금'},
    ]
    assert publisher.parse_effective_schedule(b'no schedule lines\n') == []


def test_snapshot_identity_reads_staged_listing(tmp_path):
    (tmp_path / 'file.txt').write_text('content')
    subprocess = __import__('subprocess')
    subprocess.run(['git', 'init', '-q', tmp_path], check=True)
    subprocess.run(['git', '-C', str(tmp_path), 'add', '.'], check=True)
    env = {'PATH': os.environ.get('PATH', os.defpath)}
    snapshot_id, commit = publisher.snapshot_identity(tmp_path, env)
    assert snapshot_id and commit is None  # staged but never committed


# ---------------------------------------------------------------------------
# Off-by-one intervals (finding 1 regression)
def test_closure_flip_interval_is_half_open():
    prev, curr = date(2026, 12, 31), date(2027, 1, 1)
    closed = {
        'at_prev': {'until': '2026-12-31'},   # shown yesterday, hidden today -> counted
        'at_curr': {'until': '2027-01-01'},   # still shown today -> not counted
        'before': {'until': '2026-12-30'},    # already hidden -> not counted
        'open': {'until': ''},                # no date -> not counted
    }
    assert rm.closure_flip_count(closed, prev, curr) == 1


def test_event_expiry_interval_is_half_open():
    prev, curr = date(2026, 12, 31), date(2027, 1, 1)
    ends = [date(2026, 12, 31), date(2027, 1, 1), date(2026, 12, 30), date(2027, 1, 2)]
    assert rm.event_expiry_count(ends, prev, curr) == 1


def test_stale_flip_crosses_strict_90_day_boundary():
    prev, curr = date(2027, 1, 1), date(2027, 1, 2)
    assert rm.stale_flip_count([prev - timedelta(days=90)], prev, curr) == 1
    assert rm.stale_flip_count([prev - timedelta(days=91)], prev, curr) == 0
    assert rm.stale_flip_count([prev - timedelta(days=89)], prev, curr) == 0


def test_date_effects_aggregates_filesystem_flips(tmp_path):
    prev, curr = date(2026, 12, 31), date(2027, 1, 1)
    content = tmp_path / 'site/content'
    (tmp_path / 'data/verified').mkdir(parents=True)
    content.mkdir(parents=True)
    (content / 'closed_days.json').write_text(json.dumps({
        'flip': {'until': '2026-12-31', 'closed': 'x', 'source': 'Official page',
                 'url': 'https://example.test', 'checked': '2026-01-01'},
        'stay': {'until': '2027-01-01', 'closed': 'x', 'source': 'Official page',
                 'url': 'https://example.test', 'checked': '2026-01-01'},
    }))
    (content / 'events.json').write_text(json.dumps({'ev': {'slug': 'ev'}}))
    (tmp_path / 'events.csv').write_text('name,end_date\nev,2026-12-31\n')
    (tmp_path / 'data/verified/events.json').write_text(
        json.dumps({'version': 1, 'events': [{'end': '2027-01-02'}]}))
    (tmp_path / 'saunas.csv').write_text(
        'name,website,price_krw,last_verified\nSeed,https://example.test,10000,2026-10-02\n')
    (tmp_path / 'boxes.csv').write_text('name,website,drop_in_price_krw,last_verified\n')
    (content / 'closed_month.json').write_text(json.dumps({'month': '2026-11', 'items': [{}]}))

    effects = rm.date_effects(tmp_path, curr, prev)
    assert effects['date_changed'] is True
    assert effects['closed_days_flipped'] == 1
    assert effects['events_expired'] == 1
    assert effects['facts_crossed_90d'] == 1
    assert effects['closed_month_rolled'] is True
    assert effects['season_known'] is False and effects['season_boundaries'] is None


def test_date_effects_missing_previous_is_advisory_only():
    assert rm.date_effects(Path('/nonexistent'), date(2027, 1, 1), None)['date_changed'] is False


# ---------------------------------------------------------------------------
# Parity with the builder's real predicates (finding 2)
def test_parse_evidence_date_matches_builder():
    import build_site as builder
    for value in ['2026-12-31', '2026.12.31', 'Dec 31, 2026', '12/31/2026', 'not a date', '', None, 2026]:
        assert rm.parse_evidence_date(value) == builder.parse_evidence_date(value)


def test_is_outdated_matches_builder():
    import build_site as builder
    today = date(2027, 1, 1)
    for value in [today, today - timedelta(days=90), today - timedelta(days=91),
                  today - timedelta(days=89), None]:
        assert rm.is_outdated(value, today) == builder.is_outdated(value, today)


def test_closure_flip_matches_builder_closure_is_active():
    import build_site as builder
    prev, curr = date(2026, 12, 31), date(2027, 1, 1)

    def make(until):
        return {'closed': 'Closed for maintenance', 'source': 'Official page',
                'url': 'https://example.test/closure', 'checked': '2026-01-01', 'until': until}

    closed = {'a': make('2026-12-31'), 'b': make('2027-01-01'), 'c': make('2026-12-30'),
              'd': make('2027-01-02'), 'e': make('')}
    builder_flip = sum(1 for c in closed.values()
                       if builder.closure_is_active(c, prev) and not builder.closure_is_active(c, curr))
    assert rm.closure_flip_count(closed, prev, curr) == builder_flip == 1


# ---------------------------------------------------------------------------
# Run-record and external-report validation
def _valid_run():
    return {
        'schema_version': 1, 'disposition': 'no_change', 'reason': 'input_unchanged',
        'attempt_id': None, 'release_id': None, 'previous_id': 'a' * 64,
        'snapshot_id': 'b' * 64, 'commit': 'c' * 40, 'applied_data_sha256': 'd' * 64,
        'kst_date': '2027-01-01',
        'environment_version': {'publisher': 'collx-05:1', 'python': None},
        'request_ids': [], 'change_ids': [],
        'result': None,
        'stages': {
            'build': {'status': 'skipped', 'elapsed_ms': 0, 'leak_check': None},
            'pytest': {'status': 'skipped', 'elapsed_ms': 0, 'scope': 'tests',
                       'collected': None, 'passed': None, 'failed': None, 'skipped': None},
            'seal': {'status': 'skipped', 'elapsed_ms': 0, 'reason': None},
            'upload': {'status': 'skipped', 'elapsed_ms': 0, 'deploy_exit': None,
                       'marker': None, 'retries': 0},
            'wait': {'lock_hold_ms': 0, 'daemon_hold_ms': 0, 'backup_ms': 0, 'db_ms': 0,
                     'checkout_verify_ms': 0, 'hold_ms': 0, 'total_ms': 0},
        },
        'date_effects': None, 'lock_contention': None, 'external': None,
    }


def test_validate_run_accepts_all_branches():
    assert rm.validate_run(_valid_run())['disposition'] == 'no_change'
    deployed = _valid_run()
    deployed['disposition'] = 'deployed'
    deployed['attempt_id'] = 'e' * 32
    deployed['release_id'] = 'f' * 64
    deployed['result'] = {'manifest_sha256': '1' * 64, 'page_count': 12,
                          'venue_count': 3, 'total_bytes': 9000}
    deployed['stages']['build'] = {'status': 'ok', 'elapsed_ms': 10, 'leak_check': 'ok'}
    deployed['stages']['pytest'] = {'status': 'ok', 'elapsed_ms': 10, 'scope': 'tests',
                                    'collected': 120, 'passed': 118, 'failed': 0, 'skipped': 2}
    deployed['stages']['seal'] = {'status': 'ok', 'elapsed_ms': 10, 'reason': None}
    deployed['stages']['upload'] = {'status': 'confirmed', 'elapsed_ms': 10,
                                    'deploy_exit': 0, 'marker': 'confirmed', 'retries': 0}
    assert rm.validate_run(deployed)['disposition'] == 'deployed'

    contention = _valid_run()
    contention['disposition'] = 'already_running'
    contention['reason'] = None
    contention['snapshot_id'] = None
    contention['commit'] = None
    contention['applied_data_sha256'] = None
    contention['date_effects'] = None
    contention['lock_contention'] = {'at': '2027-01-01T06:00:00+09:00', 'waited_ms': 0,
                                     'lock': 'deploy.lock', 'note': 'nonblocking_flock'}
    assert rm.validate_run(contention)['disposition'] == 'already_running'


def test_validate_run_rejects_bad_disposition_and_shapes():
    bad = _valid_run()
    bad['disposition'] = 'nope'
    with pytest.raises(rm.GateError, match='run_record_invalid'):
        rm.validate_run(bad)
    bad = _valid_run()
    bad['stages']['wait']['total_ms'] = -1
    with pytest.raises(rm.GateError, match='run_record_invalid'):
        rm.validate_run(bad)
    bad = _valid_run()
    bad['kst_date'] = '2027/01/01'
    with pytest.raises(rm.GateError, match='run_record_invalid'):
        rm.validate_run(bad)


def _external_report(release_id='a' * 64, manifest_sha256='b' * 64, **overrides):
    report = {
        'schema_version': 1, 'release_id': release_id, 'manifest_sha256': manifest_sha256,
        'environment': {'publisher': None, 'python': '3.11.9'},
        'pytest': {'calls': 1, 'scope': 'tests', 'collected': None, 'passed': 120,
                   'failed': 0, 'skipped': 2, 'elapsed_ms': 4500},
        'build': {'elapsed_ms': 2100},
        'leak_check': {'status': 'ok', 'elapsed_ms': 80},
        'upload': {'status': 'ok', 'elapsed_ms': 90000},
        'lock_wait_ms': 1500,
    }
    report.update(overrides)
    return report


def test_validate_external_report_binding_and_secrets():
    binding = {'release_id': 'a' * 64, 'manifest_sha256': 'b' * 64}
    assert rm.validate_external_report(_external_report(), binding) is not None
    with pytest.raises(rm.GateError, match='external_report_invalid'):
        rm.validate_external_report(_external_report(manifest_sha256='c' * 64), binding)
    with pytest.raises(rm.GateError, match='external_report_invalid'):
        rm.validate_external_report(_external_report(environment={'publisher': None}), binding)
    with pytest.raises(rm.GateError, match='external_report_invalid'):
        rm.validate_external_report(
            _external_report(environment={'publisher': None, 'python': 'x@y'}), binding)
    with pytest.raises(rm.GateError, match='external_report_invalid'):
        rm.validate_external_report(
            _external_report(pytest={'calls': 1, 'scope': 'a' * 9000}), binding)


# ---------------------------------------------------------------------------
# release_contract report action
def _report_env(tmp_path, monkeypatch, lock_fd=None):
    monkeypatch.setenv('HANSET_PUBLISH_LOCK_FILE', str(tmp_path / 'deploy.lock'))
    monkeypatch.setenv('HANSET_PUBLISH_LOCK_FD', str(lock_fd))
    monkeypatch.setenv('HANSET_PUBLISH_EXPECTED', str(tmp_path / 'expected.json'))
    monkeypatch.setenv('HANSET_PUBLISH_RELEASE_ID', 'a' * 64)
    monkeypatch.setenv('HANSET_PUBLISH_RECEIPT', str(tmp_path / 'receipt.json'))
    monkeypatch.setenv('HANSET_PUBLISH_UPLOAD_STARTED', str(tmp_path / 'started.json'))
    monkeypatch.setenv('HANSET_PUBLISH_REPORT', str(tmp_path / 'external-report.json'))


def test_release_contract_report_action(tmp_path, monkeypatch):
    from scripts import release_contract
    manifest = rm.manifest_for({'index.html': {'sha256': '1' * 64, 'bytes': 1}}, None)
    (tmp_path / 'expected.json').write_text(rm.canonical(manifest).decode())
    release_id = 'a' * 64
    binding = release_contract.receipt_binding(release_id, manifest)
    report = _external_report(release_id, binding['manifest_sha256'])
    report_path = tmp_path / 'report.json'
    report_path.write_text(json.dumps(report))

    lockfile = tmp_path / 'deploy.lock'
    fd = os.open(lockfile, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        _report_env(tmp_path, monkeypatch, lock_fd=fd)
        release_contract.operations('report', str(report_path))
    finally:
        os.close(fd)
    assert rm.read_json(tmp_path / 'external-report.json') == report


def test_release_contract_report_rejects_bad_binding(tmp_path, monkeypatch):
    from scripts import release_contract
    manifest = rm.manifest_for({'index.html': {'sha256': '1' * 64, 'bytes': 1}}, None)
    (tmp_path / 'expected.json').write_text(rm.canonical(manifest).decode())
    report_path = tmp_path / 'report.json'
    report_path.write_text(json.dumps(_external_report('a' * 64, 'b' * 64)))

    lockfile = tmp_path / 'deploy.lock'
    fd = os.open(lockfile, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        _report_env(tmp_path, monkeypatch, lock_fd=fd)
        with pytest.raises(rm.GateError):
            release_contract.operations('report', str(report_path))
    finally:
        os.close(fd)


def test_release_contract_report_rejects_lock_not_held(tmp_path, monkeypatch):
    from scripts import release_contract
    manifest = rm.manifest_for({'index.html': {'sha256': '1' * 64, 'bytes': 1}}, None)
    (tmp_path / 'expected.json').write_text(rm.canonical(manifest).decode())
    report_path = tmp_path / 'report.json'
    report_path.write_text(json.dumps(_external_report()))

    lockfile = tmp_path / 'deploy.lock'
    fd = os.open(lockfile, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        _report_env(tmp_path, monkeypatch, lock_fd=fd)
        with pytest.raises(ValueError):
            release_contract.operations('report', str(report_path))
    finally:
        os.close(fd)
