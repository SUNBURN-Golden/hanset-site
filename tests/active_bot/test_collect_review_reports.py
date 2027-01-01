"""Offline reports use de-identified management totals and miniature task queues."""
from argparse import Namespace
import json
from pathlib import Path
import subprocess

import pytest

from hanset_active.collect.diagnostics import dispatch
from hanset_active.collect.review_reports import EXPECTED, daemon_audit, monthly

HEADER = 'date,channel,metric,value\n'

STAGE_MODELS = {stage: {'model': 'gpt-6.3-astra', 'effort': 'max'} for stage in
                ('design', 'writing', 'design-review', 'build-review', 'audit')}


def v2_policy(**stage_overrides):
    stages = {stage: dict(spec) for stage, spec in STAGE_MODELS.items()}
    for stage, spec in stage_overrides.items():
        stages[stage] = dict(spec)
    return {'hold': True, 'stages': stages, 'audit_every_merged_prs': 10}


def v2_baseline(**overrides):
    data = {'baseline_version': 2, 'reviewed_at': '2027-01-01', 'hold': True,
            'stages': {stage: dict(spec) for stage, spec in STAGE_MODELS.items()},
            'audit_every_merged_prs': 10}
    data.update(overrides)
    return data


def stage_record(task, stage, *, model='gpt-6.3-astra', effort='max', result='pass',
                 base='a' * 40, head='b' * 40, change_set='cs-1', session='s-write',
                 finished_at='2027-01-01T01:00:00+09:00', retry_of=None, failure_reason=None):
    return {'task': task, 'stage': stage, 'session': session, 'model': model,
            'effort': effort, 'result': result, 'base': base, 'head': head,
            'change_set': change_set, 'finished_at': finished_at,
            'retry_of': retry_of, 'failure_reason': failure_reason}


def write_jsonl(path, records):
    path.write_text(''.join(json.dumps(r, sort_keys=True) + '\n' for r in records), encoding='utf-8')


def full_pass_records(task='1229b-02'):
    return [
        stage_record(task, 'design', session='s-design', finished_at='2027-01-01T00:00:00+09:00'),
        stage_record(task, 'writing', session='s-write', finished_at='2027-01-01T01:00:00+09:00'),
        stage_record(task, 'design-review', session='s-dr', finished_at='2027-01-01T02:00:00+09:00'),
        stage_record(task, 'build-review', session='s-br', finished_at='2027-01-01T03:00:00+09:00'),
        stage_record(task, 'audit', session='s-audit', finished_at='2027-01-01T04:00:00+09:00'),
    ]


def make_queue(tmp_path, policy, *, task='1229b-02', stage='design'):
    for folder in ('running', 'inbox', 'done', 'failed', 'audits', f'worktrees/{task}'):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / f'worktrees/{task}/.git').mkdir()
    (tmp_path / 'policy.json').write_text(json.dumps(policy))
    (tmp_path / 'status.json').write_text(json.dumps({
        'version': 1, 'mergedPrs': 40, 'auditedThrough': 30, 'updatedAt': '2027-01-01',
        'active': {'file': 'active.md', 'id': task, 'stage': stage,
                   'worktree': str(tmp_path / f'worktrees/{task}'), 'outputs': {'build': 'private'}}}))
    (tmp_path / 'running/active.md').write_text('')
    for name in ('done/audit-000010.md', 'failed/audit-000020.md', 'audits/audit-000010.md',
                 'audits/audit-000020.md', 'done/audit-000030.md'):
        (tmp_path / name).write_text('private')
    return tmp_path


def patch_head(monkeypatch, queue, head='b' * 40):
    status = json.loads((queue / 'status.json').read_text())
    worktree = Path(status['active']['worktree'])

    def run(command, **kwargs):
        assert command == ['git', '--no-optional-locks', '-C', str(worktree),
                           'rev-parse', '--verify', 'HEAD']
        return subprocess.CompletedProcess(command, 0, head)
    monkeypatch.setattr(subprocess, 'run', run)


def audit_args(queue, *, base='a' * 7, baseline=None, stages=None, retry_ticket=False):
    return Namespace(collect_command='daemon-audit', queue=queue, policy=queue / 'policy.json',
                     base=base, data_dir=queue, json=True,
                     baseline=baseline, stages=stages, retry_ticket=retry_ticket)


def test_monthly_totals_and_missing_revenue(tmp_path, capsys):
    path = tmp_path / 'stats.csv'
    path.write_text(HEADER + '2026-11,site,monthly_users,20\n'
                    '2026-11-01,instagram,saves,4\n2026-11-02,instagram,saves,2\n'
                    '2026-12,manual,revenue_krw,0\n2026-12,search_console,clicks,13\n')
    assert dispatch(Namespace(collect_command='monthly', input=path, data_dir=tmp_path, json=True)) == 0
    assert json.loads(capsys.readouterr().out) == {
        'state': 'ok', 'rows': 5,
        'months': {
            '2026-11': {'site': {'monthly_users': 20}, 'instagram': {'saves': 6}},
            '2026-12': {'manual': {'revenue_krw': 0}, 'search_console': {'clicks': 13}}},
        'rates': {
            '2026-11': {'instagram': {'saves_rate': None}},
            '2026-12': {'search_console': {'ctr': None}}},
        'sections': {
            '2026-11': {'social': {'instagram': {'saves': 6}}},
            '2026-12': {'search': {'search_console': {'clicks': 13}},
                        'inquiries_contracts': {'manual': {'revenue_krw': 0}}}}}


@pytest.mark.parametrize('rows', [
    '2026-12-31,site,monthly_users,1',
    '2026-11-01,manual,contracts,1\n2026-11,manual,contracts,1',
    '2026-11,manual,contracts,1\n2026-11-01,manual,contracts,1',
    '2026-11-01,manual,contracts,1\n2026-11-01,manual,contracts,1',
    '2026-12-32,manual,contracts,1', '2026-12,manual,freeform,1',
    '2026-12,private,contracts,1', '2026-12,manual,revenue_krw,-4', '2026-12,manual,revenue_krw,=1',
    '2026-12,manual,revenue_krw,0,unapproved', '"not closed',
])
def test_monthly_rejects_unapproved_or_ambiguous_rows(tmp_path, rows):
    path = tmp_path / 'stats.csv'
    path.write_text(HEADER + rows)
    with pytest.raises(ValueError):
        monthly(path)


def _monthly(tmp_path, rows):
    path = tmp_path / 'stats.csv'
    path.write_text(HEADER + rows)
    return monthly(path)


def test_monthly_ctr_monthly_total(tmp_path):
    report = _monthly(tmp_path, '2026-12,search_console,clicks,13\n2026-12,search_console,impressions,100\n')
    assert report['rates']['2026-12']['search_console']['ctr'] == 0.13


def test_monthly_ctr_same_day_daily(tmp_path):
    report = _monthly(tmp_path, '2026-12-01,search_console,clicks,5\n'
                      '2026-12-01,search_console,impressions,100\n')
    assert report['rates']['2026-12']['search_console']['ctr'] == 0.05


def test_monthly_ctr_different_days_null(tmp_path):
    report = _monthly(tmp_path, '2026-12-01,search_console,clicks,5\n'
                      '2026-12-02,search_console,impressions,100\n')
    assert report['rates']['2026-12']['search_console']['ctr'] is None
    assert report['months']['2026-12']['search_console'] == {'clicks': 5, 'impressions': 100}


def test_monthly_ctr_monthly_vs_daily_null(tmp_path):
    report = _monthly(tmp_path, '2026-12,search_console,clicks,13\n'
                      '2026-12-01,search_console,impressions,100\n')
    assert report['rates']['2026-12']['search_console']['ctr'] is None


def test_monthly_rate_missing_denominator_null(tmp_path):
    report = _monthly(tmp_path, '2026-12,search_console,clicks,13\n')
    assert report['rates']['2026-12']['search_console']['ctr'] is None


def test_monthly_rate_zero_denominator_null(tmp_path):
    report = _monthly(tmp_path, '2026-12,search_console,clicks,5\n'
                      '2026-12,search_console,impressions,0\n')
    assert report['rates']['2026-12']['search_console']['ctr'] is None


def test_monthly_rate_real_zero_numerator(tmp_path):
    report = _monthly(tmp_path, '2026-12,search_console,clicks,0\n'
                      '2026-12,search_console,impressions,10\n')
    assert report['rates']['2026-12']['search_console']['ctr'] == 0.0


def test_monthly_youtube_shares_rate(tmp_path):
    report = _monthly(tmp_path, '2026-12,youtube,shares,3\n2026-12,youtube,views,10\n')
    assert report['rates']['2026-12']['youtube']['shares_rate'] == 0.3


def test_monthly_newsletter_ctr(tmp_path):
    report = _monthly(tmp_path, '2026-12,newsletter,clicks,4\n2026-12,newsletter,sent,20\n')
    assert report['rates']['2026-12']['newsletter']['ctr'] == 0.2


def test_monthly_rate_missing_operands_omitted(tmp_path):
    report = _monthly(tmp_path, '2026-11,instagram,saves,6\n')
    assert report['rates']['2026-11']['instagram'] == {'saves_rate': None}


def test_monthly_manual_new_metrics(tmp_path):
    report = _monthly(tmp_path, '2026-12-01,manual,valid_partnership_inquiries,2\n'
                      '2026-12-02,manual,valid_partnership_inquiries,1\n'
                      '2026-12,manual,proposals_sent,5\n')
    assert report['months']['2026-12']['manual'] == {
        'valid_partnership_inquiries': 3, 'proposals_sent': 5}
    assert 'manual' not in report['rates'].get('2026-12', {})
    assert report['sections']['2026-12']['inquiries_contracts']['manual'] == {
        'valid_partnership_inquiries': 3, 'proposals_sent': 5}


def test_monthly_rejects_typo_metric(tmp_path):
    with pytest.raises(ValueError):
        _monthly(tmp_path, '2026-12,manual,valid_partnership_inquirie,1\n')


def test_monthly_empty_csv(tmp_path):
    assert _monthly(tmp_path, '') == {'state': 'ok', 'rows': 0, 'months': {}, 'rates': {}, 'sections': {}}


@pytest.mark.parametrize('metric', ['reservation_rate', 'dwell_time', 'partner_conversion'])
def test_monthly_rejects_unmeasured_metrics(tmp_path, metric):
    with pytest.raises(ValueError):
        _monthly(tmp_path, f'2026-12,manual,{metric},1\n')


@pytest.mark.parametrize('value', ['010-0000-0000', 'hanset@soulbound.co.kr', '02-123-4567'])
def test_monthly_rejects_pii_values(tmp_path, value):
    with pytest.raises(ValueError):
        _monthly(tmp_path, f'2026-12,manual,contracts,{value}\n')


def test_monthly_partial_equals_full(tmp_path):
    full = tmp_path / 'full.csv'
    full.write_text(HEADER + '2026-11-01,instagram,saves,4\n2026-11-02,instagram,saves,2\n'
                    '2026-12,search_console,clicks,13\n2026-12,search_console,impressions,100\n')
    part = tmp_path / 'part.csv'
    part.write_text(HEADER + '2026-12,search_console,clicks,13\n2026-12,search_console,impressions,100\n')
    full_report = monthly(full)
    part_report = monthly(part)
    assert full_report['months']['2026-12'] == part_report['months']['2026-12']
    assert full_report['rates']['2026-12'] == part_report['rates']['2026-12']
    assert full_report['sections']['2026-12'] == part_report['sections']['2026-12']


def test_monthly_dispatch_includes_rates_sections(tmp_path, capsys):
    path = tmp_path / 'stats.csv'
    path.write_text(HEADER + '2026-12,search_console,clicks,13\n2026-12,search_console,impressions,100\n')
    assert dispatch(Namespace(collect_command='monthly', input=path, data_dir=tmp_path, json=True)) == 0
    raw = capsys.readouterr().out
    report = json.loads(raw)
    assert report['rates']['2026-12']['search_console']['ctr'] == 0.13
    assert report['sections']['2026-12']['search']['search_console']['clicks'] == 13
    for token in ('010-0000-0000', 'hanset@soulbound.co.kr', '@'):
        assert token not in raw


@pytest.fixture
def queue(tmp_path):
    for folder in ('running', 'inbox', 'done', 'failed', 'audits', 'worktrees/active'):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / 'worktrees/active/.git').mkdir()
    (tmp_path / 'policy.json').write_text(json.dumps(EXPECTED))
    (tmp_path / 'running/active.md').write_text('Qwen-only')
    (tmp_path / 'inbox/1218a-01-retry.md').write_text('DeepSeek-only')
    (tmp_path / 'inbox/1214a-01-backlog.md').write_text('Qwen is the only model')
    (tmp_path / 'status.json').write_text(json.dumps({
        'version': 1, 'mergedPrs': 40, 'auditedThrough': 30, 'updatedAt': '2026-01-01',
        'active': {'file': 'active.md', 'id': 'active', 'stage': 'build-review',
                   'worktree': str(tmp_path / 'worktrees/active'), 'outputs': {'build': 'private'}}}))
    for name in ('done/audit-000010.md', 'failed/audit-000020.md', 'audits/audit-000010.md',
                 'audits/audit-000020.md', 'done/audit-000030.md'):
        (tmp_path / name).write_text('private')
    return tmp_path


def test_queue_drift_and_independent_outcomes(queue, monkeypatch, capsys):
    patch_head(monkeypatch, queue)
    before = {p: p.read_bytes() for p in queue.rglob('*') if p.is_file()}
    assert dispatch(audit_args(queue)) == 0
    raw = capsys.readouterr().out
    assert 'private' not in raw and str(queue) not in raw
    report = json.loads(raw)
    assert report['hold'] and report['stage_held'] and not report['policy_mismatch']
    assert report['head_vs_base'] == 'different' and 'retry_ticket_rank' not in report
    assert report['baseline'] == 'snapshot' and report['baseline_version'] is None
    assert report['legacy_model_instructions'] == {'running': 1, 'inbox': 1}
    assert report['audit'] == dict(attempted_through=30, confirmed_through=10, merged_prs=40,
                                   outcomes={'completed': 1, 'failed': 1, 'unknown': 1}, due=True)
    assert {p: p.read_bytes() for p in queue.rglob('*') if p.is_file()} == before


def test_retry_ticket_flag_gates_probe(queue, monkeypatch, capsys):
    patch_head(monkeypatch, queue)
    assert dispatch(audit_args(queue, retry_ticket=True)) == 0
    assert json.loads(capsys.readouterr().out)['retry_ticket_rank'] == 2


def test_daemon_rejects_unexpected_tree_and_policy_drift(queue, monkeypatch):
    monkeypatch.setattr(subprocess, 'run', lambda *_a, **_k: pytest.fail('unsafe git call'))
    policy = queue / 'policy.json'
    policy.write_text(json.dumps(dict(EXPECTED, hold=False, reviewOnQuota='other')))
    (queue / 'running/unexpected.md').write_text('')
    status = json.loads((queue / 'status.json').read_text())
    status['active']['worktree'] = str(queue / 'outside')
    (queue / 'status.json').write_text(json.dumps(status))
    report = daemon_audit(queue, policy, 'a' * 7)
    assert report['policy_mismatch'] == ['hold', 'reviewOnQuota']
    assert report['running_mismatch'] and report['head_vs_base'] == 'worktree_mismatch'
    assert not report['stage_held']
    (queue / 'inbox/link.md').symlink_to(queue / 'status.json')
    with pytest.raises(ValueError):
        daemon_audit(queue, policy, 'a' * 7)
    with pytest.raises(ValueError):
        daemon_audit(queue, policy, '--help')


def test_file_mode_matching_baseline_passes(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    write_jsonl(tmp_path / 'stages.jsonl', full_pass_records())
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['baseline'] == 'file' and report['baseline_version'] == 2
    assert report['policy_mismatch'] == [] and report['hold_mismatch'] is False
    assert report['verified_stages'] == 5 and report['unverified_stages'] == 0
    assert [v['status'] for v in report['stage_verification'].values()] == ['verified'] * 5
    assert report['stage_config']['writing']['status'] == 'match'


def test_file_mode_no_evidence_is_unknown(monkeypatch, tmp_path, capsys):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['verified_stages'] == 0 and report['unverified_stages'] == 5
    assert all(v['status'] == 'unknown' for v in report['stage_verification'].values())
    assert dispatch(audit_args(queue, baseline=baseline)) == 0  # default-absent is tolerated
    assert json.loads(capsys.readouterr().out)['state'] == 'ok'


def test_effort_mismatch_not_verified(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    records = full_pass_records()
    records[1] = stage_record('1229b-02', 'writing', effort='medium')
    write_jsonl(tmp_path / 'stages.jsonl', records)
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['stage_verification']['writing']['status'] == 'effort_mismatch'
    assert report['stage_verification']['writing']['effort'] == 'medium'
    assert report['verified_stages'] == 4


def test_model_mismatch_not_verified(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    records = full_pass_records()
    records[1] = stage_record('1229b-02', 'writing', model='neon', effort='max')
    write_jsonl(tmp_path / 'stages.jsonl', records)
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['stage_verification']['writing']['status'] == 'model_mismatch'
    assert report['stage_verification']['writing']['model'] == 'neon'
    assert report['stage_verification']['writing']['effort'] == 'max'
    assert report['verified_stages'] == 4


def test_missing_audit_record_unknown(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    write_jsonl(tmp_path / 'stages.jsonl', full_pass_records()[:-1])
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['stage_verification']['audit']['status'] == 'unknown'
    assert report['verified_stages'] == 4


def test_audit_fail_not_verified(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    records = full_pass_records()
    records[4] = stage_record('1229b-02', 'audit', session='s-audit',
                              finished_at='2027-01-01T04:00:00+09:00', result='fail')
    write_jsonl(tmp_path / 'stages.jsonl', records)
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['stage_verification']['audit']['status'] == 'failed:fail'
    assert report['verified_stages'] == 4


def test_stale_head_and_base_not_verified(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    records = full_pass_records()
    records[0] = stage_record('1229b-02', 'design', session='s-design',
                              finished_at='2027-01-01T00:00:00+09:00', head='c' * 40)
    records[1] = stage_record('1229b-02', 'writing', base='f' * 40)
    write_jsonl(tmp_path / 'stages.jsonl', records)
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['stage_verification']['design']['status'] == 'head_mismatch'
    assert report['stage_verification']['writing']['status'] == 'base_mismatch'
    assert report['verified_stages'] == 3


def test_no_active_task_no_pass(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    status = json.loads((queue / 'status.json').read_text())
    status['active'] = {}
    (queue / 'status.json').write_text(json.dumps(status))
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    write_jsonl(tmp_path / 'stages.jsonl', full_pass_records())
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['head_vs_base'] == 'idle'
    assert report['running_mismatch']  # running/active.md with no active task
    assert report['stage_verification'] == {}
    assert report['verified_stages'] == 0 and report['unverified_stages'] == 0


def test_retry_unchanged_not_verified(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    first = stage_record('1229b-02', 'writing', session='s-write', finished_at='2027-01-01T01:00:00+09:00')
    second = stage_record('1229b-02', 'writing', session='s-write', finished_at='2027-01-01T01:30:00+09:00')
    write_jsonl(tmp_path / 'stages.jsonl', [first, second])
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['stage_verification']['writing']['status'] == 'retry_unchanged'
    assert report['stage_verification']['writing']['retry_condition_changed'] is False
    assert report['verified_stages'] == 0


def test_retry_prior_fail_unchanged_not_verified(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    first = stage_record('1229b-02', 'writing', session='s-write', result='fail',
                         finished_at='2027-01-01T01:00:00+09:00')
    second = stage_record('1229b-02', 'writing', session='s-write',
                          finished_at='2027-01-01T01:30:00+09:00')
    write_jsonl(tmp_path / 'stages.jsonl', [first, second])
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['stage_verification']['writing']['status'] == 'retry_unchanged'
    assert report['verified_stages'] == 0


def test_retry_changed_condition_verified(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    first = stage_record('1229b-02', 'writing', session='s-write', base='a' * 40,
                         finished_at='2027-01-01T01:00:00+09:00')
    second = stage_record('1229b-02', 'writing', session='s-write', base='a' * 7 + '1' * 33,
                          finished_at='2027-01-01T01:30:00+09:00')
    write_jsonl(tmp_path / 'stages.jsonl', [first, second])
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['stage_verification']['writing']['status'] == 'verified'
    assert report['stage_verification']['writing']['retry_condition_changed'] is True
    assert report['verified_stages'] == 1


def test_file_mode_readonly(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    write_jsonl(tmp_path / 'stages.jsonl', full_pass_records())
    patch_head(monkeypatch, queue)
    paths = [queue / 'policy.json', baseline, tmp_path / 'stages.jsonl', queue / 'status.json']
    before = {p: p.read_bytes() for p in paths}
    daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert {p: p.read_bytes() for p in paths} == before


def test_baseline_equals_policy_rejected(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    patch_head(monkeypatch, queue)
    with pytest.raises(ValueError):
        daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=queue / 'policy.json')


def test_stages_explicit_missing_errors(monkeypatch, tmp_path, capsys):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    patch_head(monkeypatch, queue)
    assert dispatch(audit_args(queue, baseline=baseline, stages=tmp_path / 'missing.jsonl')) == 2
    assert json.loads(capsys.readouterr().out)['state'] == 'error'


def test_file_mode_leak_safety(monkeypatch, tmp_path, capsys):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    write_jsonl(tmp_path / 'stages.jsonl', full_pass_records())
    patch_head(monkeypatch, queue)
    assert dispatch(audit_args(queue, baseline=baseline)) == 0
    raw = capsys.readouterr().out
    assert 'private' not in raw and str(queue) not in raw
    for token in ('"session"', '"base"', '"head"', '"change_set"', '"failure_reason"', '"retry_of"'):
        assert token not in raw
    assert 'b' * 40 not in raw and 'a' * 40 not in raw and 'cs-1' not in raw and 's-write' not in raw


def test_missing_review_evidence_not_verified(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    records = full_pass_records()
    records[2] = stage_record('1229b-02', 'design-review', session=None,
                              finished_at='2027-01-01T02:00:00+09:00')
    records[3] = stage_record('1229b-02', 'build-review', session='s-br', change_set=None,
                              finished_at='2027-01-01T03:00:00+09:00')
    write_jsonl(tmp_path / 'stages.jsonl', records)
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['stage_verification']['design-review']['status'] == 'session_not_split'
    assert report['stage_verification']['design-review']['session_distinct'] is False
    assert report['stage_verification']['build-review']['status'] == 'change_set_mismatch'
    assert report['stage_verification']['build-review']['change_set_ok'] is False
    assert report['verified_stages'] == 3


def test_head_unavailable_not_verified(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    write_jsonl(tmp_path / 'stages.jsonl', full_pass_records())
    status = json.loads((queue / 'status.json').read_text())
    status['active']['worktree'] = str(queue / 'outside')
    (queue / 'status.json').write_text(json.dumps(status))
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['head_vs_base'] == 'worktree_mismatch'
    assert report['verified_stages'] == 0
    assert all(v['head_ok'] is False and v['status'] == 'head_mismatch'
               for v in report['stage_verification'].values())


@pytest.mark.parametrize('bad_line', [
    '{"task":"1229b-02","stage":"wri',      # truncated JSON (partial append)
    'not-json',                             # JSON decode error
    '42',                                   # non-dict JSON
    '{"stage":"writing"}',                  # missing task
    '{"task":"1229b-02","model":"gpt-6.3-astra"}',  # missing stage
])
def test_trailing_malformed_line_unknown(bad_line, monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    lines = [json.dumps(r) for r in full_pass_records()] + [bad_line]
    (tmp_path / 'stages.jsonl').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['verified_stages'] == 0
    assert all(v['status'] == 'unknown' for v in report['stage_verification'].values())


def test_invalid_active_id_no_pass(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    status = json.loads((queue / 'status.json').read_text())
    status['active']['id'] = 123
    (queue / 'status.json').write_text(json.dumps(status))
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    write_jsonl(tmp_path / 'stages.jsonl', full_pass_records())
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['head_vs_base'] == 'unavailable'
    assert report['stage_verification'] == {}
    assert report['verified_stages'] == 0 and report['unverified_stages'] == 0


def test_retry_model_alias_only_not_verified(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    first = stage_record('1229b-02', 'writing', session='s-write', model='astra63',
                         finished_at='2027-01-01T01:00:00+09:00')
    second = stage_record('1229b-02', 'writing', session='s-write', model='gpt-6.3-astra',
                          finished_at='2027-01-01T01:30:00+09:00')
    write_jsonl(tmp_path / 'stages.jsonl', [first, second])
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    assert report['stage_verification']['writing']['status'] == 'retry_unchanged'
    assert report['stage_verification']['writing']['retry_condition_changed'] is False
    assert report['verified_stages'] == 0


def test_baseline_vs_snapshot_naming(monkeypatch, tmp_path):
    queue = make_queue(tmp_path, v2_policy())
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps(v2_baseline()))
    write_jsonl(tmp_path / 'stages.jsonl', full_pass_records())
    patch_head(monkeypatch, queue)
    report = daemon_audit(queue, queue / 'policy.json', 'a' * 7, baseline_path=baseline)
    writing = report['baseline_vs_snapshot']['stages']['writing']
    assert writing['expected'] == {'model': 'gpt-6.3-astra', 'effort': 'max'}
    assert writing['actual'] == {'model': 'gpt-6.3-astra', 'effort': 'medium'}
