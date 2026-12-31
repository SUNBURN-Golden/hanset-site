"""No real crontab, defaults, model, publisher or host stores."""
from contextlib import closing
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from hanset_active.cli import main
from hanset_active.collect import ops_health, runtime, schedules
from hanset_active.collect.handoff import Outbox
from hanset_active.collect.private_io import json_bytes
from hanset_active.util.timeutil import FakeClock, kst_now
from tests.active_bot.test_collect_web import _settings


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.delenv('HANSET_COLLECT_PROMOTION_POLICY', raising=False)
    monkeypatch.setenv('HANSET_IG_DIR', str(tmp_path / 'ig'))
    monkeypatch.setenv('HANSET_ACTIVE_DIR', str(tmp_path / 'active'))
    monkeypatch.setenv('HANSET_TWIN_DIR', str(tmp_path / 'twin'))

    def cron(command, **kwargs):
        assert command == ['crontab', '-l']
        lines = b''.join(schedules.owned_entries(daily_publish=True).values())
        for script in ('run_twin_cron.sh', 'run_active_cron.sh'):
            lines += f'15 * * * * {script}\n'.encode()
        return SimpleNamespace(returncode=0, stdout=lines + b'# commented out\nPRIVATE=sentinel\n')

    monkeypatch.setattr(ops_health.subprocess, 'run', cron)


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json_bytes(data))


def test_health_no_creation_on_empty_root(tmp_path, capsys):
    root = tmp_path / 'missing'
    assert main(['collect', 'health', '--json', '--root', str(root)]) == 0
    body = capsys.readouterr().out
    assert 'sentinel' not in body and str(tmp_path) not in body
    report = json.loads(body)
    assert not root.exists()
    assert report['cron']['state'] == 'ok'
    assert all(db['state'] == 'missing' for db in report['databases'].values())
    assert not report['publication_ready']
    assert report['promotion_policy'] == 'absent'


def test_slot_attempt_success_and_provider_recheck(tmp_path, monkeypatch):
    settings, clock = _settings(tmp_path), FakeClock()
    now = kst_now(clock)
    stamps = tmp_path / 'stamps'
    stamps.mkdir()
    for job, ext in (('wide_collect', 'attempt'), ('active', 'ok')):
        (stamps / f'{job}.{ext}').write_text(schedules.JOBS[job].latest(now).isoformat())
    (stamps / 'twin.attempt').write_text('sentinel')
    with closing(runtime.connect(settings.active_dir)) as db:
        runtime.remember_health(db, 'deepseek', clock, 'confirmed_timeout')
    report = ops_health.health(settings, clock)
    assert report['jobs']['wide_collect']['state'] == 'attempt_without_success'
    assert report['jobs']['active']['state'] == 'success'
    assert report['jobs']['twin']['state'] == 'invalid_stamp'
    assert report['databases']['runtime']['deepseek'] == 'held'
    clock.sleep(6 * 3600)
    assert ops_health.health(settings, clock)['databases']['runtime']['deepseek'] == 'recheck_due'
    monkeypatch.setattr(ops_health.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=1))
    assert ops_health._cron() == {'state': 'unavailable'}


def test_baseline_artifact_and_receipt_reconciliation(tmp_path):
    from scripts import auto_publish as publisher
    rm = publisher.rm
    outbox = Outbox(tmp_path)
    stamp = kst_now(FakeClock())
    uploads = tmp_path / 'release-artifacts'
    dist = uploads / '20260101-000000/static'
    dist.mkdir(parents=True)
    (dist / 'index.html').write_text('fixture')
    (uploads / 'LAST_UPLOADED').write_text(str(dist))
    release = {'schema_version': 1, 'created_at': stamp.isoformat(),
               'manifest': rm.artifact_manifest(dist, None)}
    rid = rm.digest(rm.canonical(release))
    put(outbox.root / 'last-deployed.json', {'schema_version': 1, 'release_id': rid})
    put(outbox.root / 'releases' / rid / 'release.json', release)
    checked = ops_health.deployments(tmp_path)
    assert checked['baseline']['state'] == 'verified'
    assert checked['artifact']['matches_baseline']
    assert not checked['automatic']['baseline_has_automatic_receipt']
    (dist / 'index.html').write_text('drift')
    for i in range(3):
        request = Outbox.request(stamp + timedelta(minutes=i), 'b' * 64, ['a' * 64])
        key = request['request_id']
        put(outbox.requests / (key + '.json'), request)
        receipt = dict(schema_version=1, request_id=key, status='deployed', release_id=rid,
                       recorded_at=stamp.isoformat(), completed_at=stamp.isoformat(),
                       deployment_attempt_id='first' if not i else 'next', generation_digest='b' * 64)
        put(outbox.receipts / '2026-01-01' / key / 'completed.json', receipt)
    put(outbox.receipts / '2026-01-01/broken/event.json', {'status': 'deployed'})
    report = ops_health.deployments(tmp_path)
    assert not report['artifact']['matches_baseline']
    assert report['automatic']['baseline_has_automatic_receipt']
    assert report['automatic']['attempts'] == {'deployed': 2}
    assert report['automatic']['invalid_receipts'] == report['automatic']['repeated_deployed_changes'] == 1
    put(outbox.root / 'releases' / rid / 'release.json', {**release, 'extra': True})
    assert ops_health.deployments(tmp_path)['baseline']['state'] == 'invalid'


@pytest.mark.parametrize('args', [['usage', '--day', 'invalid'], ['retries', '--report']])
def test_invalid_cli_input_returns_fixed_code_only(tmp_path, args, capsys):
    assert main(['collect', *args]) == 2
    assert json.loads(capsys.readouterr().out) == {'state': 'error', 'reason': 'diagnostic_input_unavailable'}
    assert not (tmp_path / 'active').exists()


def test_cron_does_not_count_comments_arguments_or_unsupported_mode(monkeypatch):
    lines = (b'0 * * * * echo /scripts/run_active_cron.sh\n'
             b'0 * * * * run_collect_cron.sh unknown\n'
             b'# 0 * * * * collect_watchdog.sh\n'
             b'0 * * * * env FLAG=1 bash /scripts/run_twin_cron.sh\n')
    monkeypatch.setattr(ops_health.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=0, stdout=lines))
    report = ops_health._cron()
    assert report['state'] == 'check_entries'
    assert report['entries']['twin'] == sum(report['entries'].values()) == 1


def test_missing_dependency_preflight(tmp_path, capsys, monkeypatch):
    import sys
    from hanset_active import __main__
    monkeypatch.setattr(sys, 'argv', ['hanset_active', 'collect', 'health', '--json'])
    monkeypatch.setitem(sys.modules, 'hanset_active.cli', None)
    assert __main__.run() == 2
    report = json.loads(capsys.readouterr().out)
    assert report['reason'] == 'dependency_missing'
    assert 'requests' in report['modules']


def test_pending_upload_confirmation_binds_release_and_manifest(tmp_path):
    from scripts import auto_publish as publisher
    rm = publisher.rm
    outbox, stamp = Outbox(tmp_path), kst_now(FakeClock())
    dist = tmp_path / 'dist'
    dist.mkdir()
    (dist / 'index.html').write_text('fixture')
    release = {'schema_version': 1, 'created_at': stamp.isoformat(),
               'manifest': rm.artifact_manifest(dist, None)}
    rid = rm.digest(rm.canonical(release))
    put(outbox.root / 'releases' / rid / 'release.json', release)
    pending = outbox.root / 'pending.json'
    put(pending, {'schema_version': 1, 'release_id': rid, 'previous_id': 'e'*64,
                  'phase': 'waiting', 'attempt': 'a'*32,
                  'requests': [outbox.request(stamp, 'b'*64, ['c'*64])]})
    folder = outbox.root / 'attempts' / ('a'*32)
    binding = publisher.receipt_binding(rid, release['manifest'])
    before = pending.read_bytes()
    assert ops_health.deployments(tmp_path)['pending']['state'] == 'no_upload_evidence'
    put(folder / 'upload-started.json', {**binding, 'outcome': 'upload_started'})
    assert ops_health.deployments(tmp_path)['pending']['state'] == 'uncertain'
    put(folder / 'confirmed.json', {**binding, 'outcome': 'confirmed', 'release_id': 'b'*64})
    assert ops_health.deployments(tmp_path)['pending']['state'] == 'uncertain'
    put(folder / 'confirmed.json', {**binding, 'outcome': 'confirmed'})
    assert ops_health.deployments(tmp_path)['pending']['state'] == 'confirmed_receipt'
    assert pending.read_bytes() == before


def test_deployments_recent_runs_and_summary(tmp_path):
    from scripts import auto_publish as publisher
    rm = publisher.rm

    def run_record(disposition):
        run = publisher.Run(previous_id='a' * 64, kst_date='2027-01-01')
        record = run.record
        record['disposition'] = disposition
        if disposition == 'deployed':
            record['environment_version']['python'] = '3.11.9'
            record['stages']['build'] = {'status': 'ok', 'elapsed_ms': 5, 'leak_check': None}
            record['stages']['pytest'] = {'status': 'ok', 'elapsed_ms': 6, 'scope': 'tests',
                                          'collected': None, 'passed': 120, 'failed': 0, 'skipped': 0}
            record['stages']['upload'] = {'status': 'confirmed', 'elapsed_ms': 8,
                                          'deploy_exit': 0, 'marker': 'confirmed', 'retries': 0}
            record['external'] = {
                'schema_version': 1, 'release_id': 'e' * 64, 'manifest_sha256': 'f' * 64,
                'environment': {'publisher': None, 'python': '3.11.9'},
                'pytest': {'calls': 1, 'scope': 'tests', 'collected': None, 'passed': 120,
                           'failed': 0, 'skipped': 0, 'elapsed_ms': 4500},
                'build': {'elapsed_ms': 2100}, 'leak_check': {'status': 'ok', 'elapsed_ms': 80},
                'upload': {'status': 'ok', 'elapsed_ms': 90000}, 'lock_wait_ms': 1500,
            }
        if disposition == 'already_running':
            record['snapshot_id'] = None
            record['applied_data_sha256'] = None
            record['lock_contention'] = {'at': '2027-01-01T06:00:00+09:00', 'waited_ms': 0,
                                         'lock': 'deploy.lock', 'note': 'nonblocking_flock'}
        return record

    runs = [run_record('deployed'), run_record('no_change'), run_record('already_running')]
    (tmp_path / 'publish').mkdir(parents=True)
    (tmp_path / 'publish/runs.jsonl').write_bytes(b''.join(rm.canonical(r) for r in runs))
    report = ops_health.deployments(tmp_path)
    assert len(report['recent_runs']) == 3
    summary = report['runs_summary']
    assert summary['count'] == 3
    assert summary['dispositions'] == {'deployed': 1, 'no_change': 1, 'already_running': 1}
    assert summary['lock_contention_count'] == 1
    assert summary['lock_contention_at'] == ['2027-01-01T06:00:00+09:00']
    assert summary['pytest_repo_calls'] == 1
    assert summary['pytest_external_calls'] == 1
    assert summary['pytest_scope_match'] == [True, False, False]
    assert summary['stage_elapsed_ms']['pytest'] == [6, 0, 0]
    assert summary['lock_hold_ms'] == [0, 0, 0]


def test_checkpoints_are_validated_without_exposing_or_replaying(tmp_path, monkeypatch):
    now = kst_now(FakeClock())
    job = 'wide_collect'
    slot = schedules.JOBS[job].latest(now)
    path = tmp_path / 'stamps' / f'{job}.completion.json'
    outbox = Outbox(tmp_path)
    saved = {'slot': slot.isoformat(), 'completed_at': now.isoformat(), 'request': None}

    def check():
        return ops_health._schedule(tmp_path, now)[job]['checkpoint']

    put(path, saved)
    assert check() == 'stamp_only'
    request = outbox.request(slot, 'a'*64, ['b'*64])
    put(path, {**saved, 'request': request})
    assert check() == 'invalid'
    monkeypatch.setattr(Outbox, 'verify_generation', lambda *_: request['change_ids'])
    assert check() == 'readiness_required'
    assert not outbox.requests.exists()
    monkeypatch.setattr(Outbox, 'ready', lambda *_: True)
    assert check() == 'unexposed'
    assert not outbox.requests.exists()
    destination = outbox.requests / (request['request_id'] + '.json')
    put(destination, {'other': 'data'})
    assert check() == 'request_conflict'
    put(destination, request)
    assert check() == 'already_exposed'
    assert destination.read_bytes() == json_bytes(request) and path.exists()
    put(path, {**saved, 'request': outbox.request(slot, 'a'*64, ['b'*64], job='daily_collect')})
    assert check() == 'invalid'


def test_glm_health_is_independent_of_deepseek(tmp_path, monkeypatch):
    settings, clock = _settings(tmp_path), FakeClock()
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', 'glm')
    with closing(runtime.connect(settings.active_dir)) as db:
        runtime.remember_health(db, 'deepseek', clock, 'insufficient_balance')
        for provider, outcome in [('deepseek', 'model_insufficient_balance'), ('glm', 'ok')]:
            attempt = runtime.dispatched(db, provider, 'sample', 'completion', clock, 1, 1)
            runtime.finished(db, attempt, outcome)
        assert ops_health.health(settings, clock)['databases']['runtime']['glm'] == 'unknown'
        runtime.remember_health(db, 'glm', clock, 'healthy')
        report = ops_health.health(settings, clock)
        assert report['model_only'] == 'glm' and not report['deepseek_only']
        observed = report['databases']['runtime']
        assert observed['deepseek'] == 'held' and observed['glm'] == 'healthy'
        assert observed['latest_100'] == {'ok': 1}
        runtime.remember_health(db, 'glm', clock, 'auth')
        assert ops_health.health(settings, clock)['databases']['runtime']['glm'] == 'held'
        clock.sleep(6 * 3600)
        assert ops_health.health(settings, clock)['databases']['runtime']['glm'] == 'recheck_due'
