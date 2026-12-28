"""Synthetic collector, publisher and private observation evidence."""
from contextlib import closing
from datetime import timedelta
import json

import pytest

from hanset_active.collect import daily_metrics as dm, runtime
from hanset_active.collect.private_io import json_bytes, replace
from hanset_active.collect.service import run_promote
from hanset_active.db import connect
from tests.active_bot.test_collect_promotion import A, B, C, HOURS, add, approval
from tests.active_bot.test_scheduled_collect import at, job

DAY = at('20T00:00').date()
NEXT = timedelta(days=1)


def put(path, data):
    replace(path, json_bytes(data))


def capture(job, day=DAY):
    job.clock.start = at('20T20:00') + (day - DAY)
    job.metrics._capture(day)
    report = job.metrics._report(day, DAY)
    assert job.metrics._valid_line(report)
    return report


def test_missing_sources_and_invalid_override(job, monkeypatch):
    row = capture(job)
    assert row.keys() == dm.SPLIT_KEYS
    assert row['collection'] == dict(pages=0, claims_new=0, unverified_total=0)
    assert row['promotion'] == dict(eligible=0, candidates=0, new_candidates_if_promoted=0, facts=0,
                                    policy_status=dm.POLICY_ABSENT, approved_url_count=0)
    assert not any(row['publish_deploy'].values())
    assert row['model_usage'] == dict(deepseek_calls=0, quota_stops=0)
    path = job.settings.data_dir / 'override.json'
    monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(path))
    invalid = capture(job)
    assert invalid['promotion_policy_absent'] == 0
    assert invalid['promotion']['policy_status'] == dm.POLICY_INVALID
    assert invalid['promotion']['approved_url_count'] is None
    put(path, dict(schema_version=1, approvals=[]))
    empty = capture(job)['promotion']
    assert (empty['policy_status'], empty['approved_url_count']) == ('ok', 0)


@pytest.mark.parametrize('initially_absent', [True, False])
def test_policy_gap_and_collection(job, monkeypatch, initially_absent):
    m = job.metrics
    path = job.settings.data_dir / 'promotion_policy.json'
    registry = dict(schema_version=1, approvals=[approval(A), approval(B), approval(A + '/', venue_key='other')])
    put(path, dict(schema_version=1, approvals=[approval(A), approval(B)]))
    with closing(connect(m.active_path)) as db, db:
        for day in ('20', '22'):
            db.execute('''INSERT INTO request_log(url,domain,ts,status,kind,bytes,transfer_complete)
                          VALUES (?, 'alpha.test',?,200,'body',5,1)''', (A, at(day + 'T09:00').isoformat()))
    for url in (A, B):
        add(job.settings, url, clock=job.clock, seen=job.clock.now().isoformat())
    assert capture(job)['promotion']['new_candidates_if_promoted'] == 1
    run_promote(job.settings, policy_path=path, clock=job.clock)
    if initially_absent:
        path.unlink()
    else:
        put(path, registry)
    m.run()
    job.clock.start = at('20T23:30')
    m.run()
    first = json.loads(m.output.read_bytes())
    assert first['promotion']['approved_url_count'] == (0 if initially_absent else 2)
    assert first['collection']['claims_new'] == 2
    assert first['promotion']['candidates'] == 1
    if initially_absent:
        put(path, registry)
    else:
        replace(path, b'broken')
    with monkeypatch.context() as patch:
        for name in ('automatic_policy', 'assess', 'pending_state', 'release_observation'):
            patch.setattr(dm, name, lambda *a, **kw: pytest.fail('reopened mutable state'))
        job.clock.start = at('21T23:30')
        m.run()
    job.clock.start = at('22T12:00')
    add(job.settings, C, seen=job.clock.now().isoformat(), clock=job.clock)
    m.run()
    job.clock.start = at('22T23:30')
    m.run()
    _, missed, last = map(json.loads, m.output.read_text().splitlines())
    assert all(missed[k] == first[k] for k in dm.INVENTORY)
    assert set(missed['promotion'].values()) == {None}
    assert missed['collection']['unverified_total'] == first['unverified_total']
    assert last['promotion']['policy_status'] == ('ok' if initially_absent else dm.POLICY_INVALID)
    assert last['promotion']['approved_url_count'] == (2 if initially_absent else None)
    for row in (first, last):
        assert row['collection']['claims_new'] > 0 and row['collection']['pages'] == 1
        assert row['promotion']['candidates'] == 1
        if row['promotion']['policy_status'] != 'ok':
            assert row['promotion']['facts'] == row['deploys'] == row['provider_calls']['deepseek'] == 0
    assert 'https://' not in m.output.read_text()


def test_conflicting_inventory(job):
    connect(job.metrics.active_path).close()
    urls = [A, B, C, 'https://delta.test/hours']
    path = job.settings.data_dir / 'promotion_policy.json'
    put(path, dict(schema_version=1, approvals=list(map(approval, urls))))
    for i, url in enumerate(urls):
        add(job.settings, url, value=HOURS if i < 2 else dict(HOURS, hours='10:00-18:00'))
    result = run_promote(job.settings, policy_path=path, clock=job.clock)
    assert {item['review_state'] for item in result['fact_candidates']} == {'needs_confirmation'}
    assert capture(job)['promotion']['candidates'] == 2


def test_quota_dispatches(job):
    with closing(runtime.connect(job.settings.active_dir)) as db:
        for i, outcome in enumerate((*dm.QUOTA, 'model_timeout', 'model_invalid', 'ok')):
            attempt = runtime.dispatched(db, 'deepseek', 'sample', 'probe' if i % 2 else 'completion',
                                         job.clock, 1, 1)
            runtime.finished(db, attempt, outcome)
        attempt = runtime.dispatched(db, 'qwen', 'sample', 'completion', job.clock, 1, 1)
        runtime.finished(db, attempt, 'rate_limited')
        job.clock.start = at('20T23:30')
        attempt = runtime.dispatched(db, 'deepseek', 'sample', 'probe', job.clock, 1, 1)
        runtime.finished(db, attempt, 'rate_limited')
    row = capture(job)
    assert row['provider_calls'] == dict(qwen=1, deepseek=7, codex=0)
    assert row['model_usage'] == dict(deepseek_calls=7, quota_stops=4)


def managed(job, body=b'A', *, confirmed=False):
    rm = dm.release_module()
    manifest = rm.manifest_for({'index.html': dict(sha256=rm.digest(body), bytes=len(body))}, None)
    record = dict(schema_version=1, created_at=job.clock.now().isoformat(), manifest=manifest)
    rid = rm.digest(rm.canonical(record))
    put(job.outbox.root / 'releases' / rid / 'release.json', record)
    if confirmed:
        put(job.outbox.root / 'last-deployed.json', dict(schema_version=1, release_id=rid))
    return rid


def waiting(job, previous_id='e'*64):
    request = job.outbox.request(at('20T10:00'), 'b'*64, ['a'*64])
    put(job.outbox.requests / (request['request_id'] + '.json'), request)
    put(job.outbox.root / 'pending.json', dict(schema_version=1, release_id=managed(job), previous_id=previous_id,
                                              phase='waiting', attempt='c'*32, requests=[request]))
    return request


def receipt(job, request, status, completed, recorded):
    key = request['request_id']
    put(job.outbox.receipts / DAY.isoformat() / key / 'batch.json',
        dict(schema_version=1, generation_digest=request['generation_digest'], request_id=key,
             status=status, completed_at=at(completed).isoformat(), recorded_at=at(recorded).isoformat(),
             deployment_attempt_id='fixture'))


@pytest.mark.parametrize('status,completed,recorded,expected', [
    ('failed', '20T19:00', '20T19:01', 'pending'),
    ('deployed', '20T21:00', '20T21:01', 'deployed'),
    ('failed', '20T20:00', '20T20:00', 'failed'),
    ('no_change', '20T21:00', '20T21:01', 'no_change'),
    ('deployed', '20T21:00', '20T23:30', 'pending'),
])
def test_waiting_and_terminal_cutoffs(job, status, completed, recorded, expected):
    request = waiting(job)
    assert capture(job)['publish_deploy']['last_successful_release_id'] is None
    (job.outbox.root / 'pending.json').unlink()
    receipt(job, request, status, completed, recorded)
    result = job.metrics._report(DAY, DAY)['publish_deploy']
    assert result['last_auto_publish_result'] == expected
    assert result['last_auto_publish_at'] == at('20T20:00' if expected == 'pending' else completed).isoformat()
    later = job.metrics._report(DAY + NEXT, DAY)
    assert later['publish_deploy']['last_auto_publish_result'] == status
    assert later['deploys'] == later['deploy_failures'] == 0


def test_waiting_only_at_observation(job):
    m = job.metrics
    put(job.outbox.root / 'pending.json', {'phase': 'waiting'})
    assert capture(job)['publish_deploy']['last_auto_publish_result'] is None
    waiting(job)
    job.clock.start = at('20T23:30')
    m._capture(DAY)
    assert m._report(DAY, DAY)['publish_deploy']['last_auto_publish_result'] is None
    assert m._report(DAY + NEXT, DAY)['publish_deploy']['last_auto_publish_result'] is None
    job.clock.start -= timedelta(seconds=1)
    m._capture(DAY)
    row = m._report(DAY, DAY)['publish_deploy']
    assert row['last_auto_publish_result'] == 'pending'
    assert row['last_auto_publish_at'] == job.clock.now().isoformat()
    assert m._report(DAY + NEXT, DAY)['publish_deploy']['last_auto_publish_result'] is None


def test_log_discrimination_and_receipt_precedence(job):
    log = job.metrics.root / 'publish' / 'publish.log'
    lines = [('20T19:00', 'publish reason=no_change'), ('20T19:30', 'readiness reason=passed'),
             ('20T20:00', 'projection reason=skipped'), ('20T21:00', 'gate reason=failed'),
             ('20T22:00', 'baseline reason=missing operation=admin'), ('20T23:30', 'publish reason=deployed')]

    def outcome():
        replace(log, ''.join(f'{at(t).isoformat()} gate={v}\n' for t, v in lines).encode())
        row = capture(job)
        assert 'gate=' not in json.dumps(row)
        return row['publish_deploy']['last_auto_publish_result']

    assert outcome() == 'no_change'
    lines.append(('20T20:00', 'publish reason=deployed'))
    assert outcome() == 'deployed'
    lines.append(('20T21:00', 'deploy reason=failed operation=publish'))
    assert outcome() == 'failed'
    request = waiting(job)
    receipt(job, request, 'no_change', '20T21:00', '20T21:01')
    assert outcome() == 'no_change'
    receipt(job, request, 'no_change', '20T21:00', '20T20:59')
    assert outcome() == 'failed'


def uploaded(job, tag='20261120-110000', body=b'A'):
    root = job.metrics.root / 'release-artifacts'
    dist = root / tag / 'static'
    replace(dist / 'index.html', body)
    replace(root / 'LAST_UPLOADED', str(dist).encode())
    return dist


def test_waiting_uses_managed_baseline_with_last_uploaded(job):
    baseline = managed(job, b'previous', confirmed=True)
    dist = uploaded(job, body=b'previous')
    waiting(job, previous_id=baseline)
    result = capture(job)['publish_deploy']
    assert result['last_successful_release_id'] == dist.parent.name
    assert result['release_source'] == 'last_uploaded'
    assert result['last_auto_publish_result'] == 'pending'
    assert result['last_auto_publish_at'] == job.clock.now().isoformat()

    managed(job, b'unrelated', confirmed=True)
    assert capture(job)['publish_deploy']['last_auto_publish_result'] is None


@pytest.mark.parametrize('gap', ['missing', 'unconfirmed', 'historical'])
def test_output_across_gap_and_out_of_order_reports(job, gap):
    m = job.metrics
    uploaded(job)
    capture(job)
    pointer = m.root / 'release-artifacts' / 'LAST_UPLOADED'
    if gap == 'historical':
        capture(job, DAY + NEXT)
        path = m._path(DAY + NEXT)
        row = json.loads(path.read_bytes())
        put(path, {**{k: v for k, v in row.items() if k not in dm.PRIVATE}, 'report_schema': 'reconfirm'})
    elif gap == 'unconfirmed':
        pointer.unlink()
        assert capture(job, DAY + NEXT)['publish_deploy']['release_source'] is None
    for i, body in enumerate((b'B', b'B', b'C'), 2):
        uploaded(job, f'202611{20+i}-110000', body)
        capture(job, DAY + i*NEXT)
    changes = {}
    for i in (4, 0, 3, 2, 1):
        report = m._report(DAY + i*NEXT, DAY)
        if gap == 'historical' and i == 1:
            assert report.keys() == dm.KEYS
            continue
        published = report['publish_deploy']
        changes[i] = published['site_output_changed']
        if i == 1:
            assert published['last_successful_release_id'] is None
    assert [changes.get(i) for i in range(5)] == [None, None, None, False, True]


def test_verified_sources_and_tree_changes(job):
    dist = uploaded(job)
    managed(job, b'other', confirmed=True)
    first = capture(job)['publish_deploy']
    assert first['release_source'] == 'last_uploaded'
    assert first['last_successful_release_id'] == dist.parent.name
    extra = dist / 'style.css'
    replace(extra, b'style')
    assert capture(job, DAY + NEXT)['publish_deploy']['site_output_changed']
    renamed = extra.rename(dist / 'layout.css')
    assert capture(job, DAY + 2*NEXT)['publish_deploy']['site_output_changed']
    renamed.unlink()
    assert capture(job, DAY + 3*NEXT)['publish_deploy']['site_output_changed']
    replace(dist.parents[1] / 'LAST_UPLOADED', b'../static')
    for i in (4, 5):
        rid = managed(job, confirmed=True)
        result = capture(job, DAY + i*NEXT)['publish_deploy']
        assert result['last_successful_release_id'] == rid and result['release_source'] == 'managed_release'
        assert result['site_output_changed'] is False
    put(job.outbox.root / 'releases' / rid / 'release.json', {'schema_version': 1})
    assert capture(job, DAY + 6*NEXT)['publish_deploy']['release_source'] is None


def test_unsafe_and_missing_artifacts(job):
    uploaded(job, '20261131-110000')
    assert capture(job)['publish_deploy']['release_source'] is None
    dist = uploaded(job)
    home = dist / 'index.html'
    home.unlink()
    assert capture(job)['publish_deploy']['release_source'] is None
    home.symlink_to(job.metrics._path(DAY))
    assert capture(job)['publish_deploy']['release_source'] is None
    home.unlink()
    replace(home, b'home')
    capture(job)
    (dist / 'page.html').symlink_to(home)
    assert capture(job, DAY + NEXT)['publish_deploy']['site_output_changed'] is None
    assert json.loads(job.metrics._path(DAY + NEXT).read_bytes())['output_fingerprint'] is None


@pytest.mark.parametrize('section,key,bad', [
    ('collection', 'extra', 1), ('collection', 'pages', False), ('collection', 'claims_new', 1),
    ('promotion', 'eligible', -1), ('promotion', 'policy_status', 'unknown'),
    ('promotion', 'facts', None), ('promotion', 'approved_url_count', 1),
    ('publish_deploy', 'last_auto_publish_result', 'failed'), ('publish_deploy', 'site_output_changed', 1),
    ('publish_deploy', 'release_source', 'last_uploaded'), ('model_usage', 'deepseek_calls', 1),
    ('model_usage', 'quota_stops', 1), ('model_usage', 'quota_stops', False),
])
def test_split_validation(job, section, key, bad):
    row = capture(job)
    row[section][key] = bad
    assert not job.metrics._valid_line(row)


def test_private_schema_and_safety(job):
    waiting(job)
    uploaded(job)
    report = capture(job)
    path = job.metrics._path(DAY)
    saved = json.loads(path.read_bytes())
    for raw in (saved['output_fingerprint'], str(job.metrics.root), 'request_id', 'generation_digest'):
        assert raw not in json.dumps(report)
    for key in dm.PRIVATE:
        put(path, {k: v for k, v in saved.items() if k != key})
        with pytest.raises(ValueError):
            job.metrics._report(DAY, DAY)
    for stamp in ('2026-11-20T23:30:00+09:00', '2026-11-20T20:00:00+00:00', 'invalid'):
        report['publish_deploy']['last_auto_publish_at'] = stamp
        assert not job.metrics._valid_line(report)


def test_duplicate_claim_receipt(job):
    from hanset_active.collect import store

    connect(job.metrics.active_path).close()
    claim = dict(field='hours', value=HOURS, quote='Sample hours', rule_id='sample.v1')
    with closing(store.connect(job.settings.data_dir)) as db:
        for expected in ('applied', 'duplicate'):
            result, _ = store.record(db, kind='web', url=A, text_hash=store.digest(A),
                                     disposition='applied', claims=[claim, claim], venue_id='sample',
                                     venue_key='sample', seen_at=job.clock.now().isoformat(), clock=job.clock)
            assert result == expected
    assert capture(job)['collection']['claims_new'] == 1


def test_glm_quota_and_historical_provider_counts(job):
    with closing(runtime.connect(job.settings.active_dir)) as db:
        for outcome in ('model_insufficient_balance', 'model_rate_limited', 'ok'):
            attempt = runtime.dispatched(db, 'glm', 'glm-5.3-flash', 'completion', job.clock, 1, 1)
            runtime.finished(db, attempt, outcome)
    row = capture(job)
    assert row['provider_calls'] == dict(qwen=0, deepseek=0, codex=0, glm=3)
    assert row['model_usage'] == dict(deepseek_calls=0, quota_stops=2)
    row['model_usage']['quota_stops'] = 4
    assert not job.metrics._valid_line(row)
    row['model_usage']['quota_stops'] = 0
    for invalid in (-1, True):
        row['provider_calls']['glm'] = invalid
        assert not job.metrics._valid_line(row)
    for name in ('glm', 'codex'):
        del row['provider_calls'][name]
        assert job.metrics._valid_line(row)
    row['provider_calls']['other'] = 1
    assert not job.metrics._valid_line(row)


def test_scheduled_progress_preserves_historical_metrics_and_filters_private_values():
    from hanset_active.collect.service import public_result

    counts = dict(reconfirm_attempted=3, reconfirm_confirmed=1, reconfirm_mismatch=1,
                  reconfirm_failed_by_reason={'source_changed': 1})
    assert dm.metrics_valid(counts, dm.RECONFIRM_KEYS)
    progress = {**counts, 'stop': 'empty', 'cohort_confirmed': 1, 'changed_fragment': 1, 'reserved': 0}
    result = public_result({'reconfirm': {**progress, 'approved_due': False, 'claim_id': 'private'}})
    assert result['reconfirm'] == progress
    assert dm.metrics_valid(result['reconfirm'], dm.RECONFIRM_KEYS)
    for obsolete in ('daily_budget', 'run_cap'):
        assert 'reconfirm' not in public_result({'reconfirm': {**progress, 'stop': obsolete}})
