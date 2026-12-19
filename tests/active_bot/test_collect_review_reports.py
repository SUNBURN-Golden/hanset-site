"""Offline reports use de-identified management totals and miniature task queues."""
from argparse import Namespace
import json
from pathlib import Path
import subprocess

import pytest

from hanset_active.collect.diagnostics import dispatch
from hanset_active.collect.review_reports import EXPECTED, daemon_audit, monthly

HEADER = 'date,channel,metric,value\n'


def test_monthly_totals_and_missing_revenue(tmp_path, capsys):
    path = tmp_path / 'stats.csv'
    path.write_text(HEADER + '2026-11,site,monthly_users,20\n'
                    '2026-11-01,instagram,saves,4\n2026-11-02,instagram,saves,2\n'
                    '2026-12,manual,revenue_krw,0\n2026-12,search_console,clicks,13\n')
    assert dispatch(Namespace(collect_command='monthly', input=path, data_dir=tmp_path, json=True)) == 0
    assert json.loads(capsys.readouterr().out) == {
        'state': 'ok', 'rows': 5, 'months': {
            '2026-11': {'site': {'monthly_users': 20}, 'instagram': {'saves': 6}},
            '2026-12': {'manual': {'revenue_krw': 0}, 'search_console': {'clicks': 13}}}}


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
    def head(command, **kwargs):
        assert command == ['git', '--no-optional-locks', '-C', str(queue / 'worktrees/active'),
                           'rev-parse', '--verify', 'HEAD']
        return subprocess.CompletedProcess(command, 0, 'b' * 40)
    monkeypatch.setattr(subprocess, 'run', head)
    before = {p: p.read_bytes() for p in queue.rglob('*') if p.is_file()}
    assert dispatch(Namespace(collect_command='daemon-audit', queue=queue, policy=queue / 'policy.json',
                              base='a' * 7, data_dir=queue, json=True)) == 0
    raw = capsys.readouterr().out
    assert 'private' not in raw and str(queue) not in raw
    report = json.loads(raw)
    assert report['hold'] and report['stage_held'] and not report['policy_mismatch']
    assert report['head_vs_base'] == 'different' and report['retry_ticket_rank'] == 2
    assert report['legacy_model_instructions'] == {'running': 1, 'inbox': 1}
    assert report['audit'] == dict(attempted_through=30, confirmed_through=10, merged_prs=40,
                                   outcomes={'completed': 1, 'failed': 1, 'unknown': 1}, due=True)
    assert {p: p.read_bytes() for p in queue.rglob('*') if p.is_file()} == before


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
