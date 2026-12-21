"""Offline management reports. No account connections or changes to queue state."""
from collections import Counter
import csv
from datetime import date
import io
import json
import os
from pathlib import Path
import re
import subprocess


CHANNELS = {
    'site': {'sessions', 'pageviews', 'monthly_users', 'returning_users', 'published'},
    'search_console': {'clicks', 'impressions'},
    'instagram': {'saves', 'shares', 'profile_link_clicks', 'impressions', 'published'},
    'newsletter': {'sent', 'clicks', 'published'},
    'youtube': {'views', 'shares', 'published'},
    'manual': {'contracts', 'renewals', 'revenue_krw', 'refunds_krw', 'published'},
}


def _read(path, limit=2_000_000):
    if (path.is_symlink() or not path.is_file() or path.stat().st_size > limit
            or any(parent.is_symlink() for parent in path.parents)):
        raise ValueError
    return path.read_text(encoding='utf-8-sig')


def monthly(path):
    """Sum non-overlapping, owner-supplied daily counts or a single monthly total.

    CSV header: date,channel,metric,value. Date is YYYY-MM-DD (KST) or YYYY-MM.
    Unique users are monthly only. Missing values stay absent, including revenue.
    """
    if path.suffix != '.csv':
        raise ValueError
    rows = csv.reader(io.StringIO(_read(path), newline=''), strict=True)
    seen, monthly_totals, months = set(), set(), {}
    try:
        if next(rows, []) != ['date', 'channel', 'metric', 'value']:
            raise ValueError
        for period, channel, metric, value in rows:
            if metric not in CHANNELS.get(channel, ()) or not re.fullmatch(r'0|[1-9][0-9]{0,14}', value):
                raise ValueError
            month = period[:7]
            if not re.fullmatch(r'[0-9]{4}-[0-9]{2}(-[0-9]{2})?', period):
                raise ValueError
            date.fromisoformat(period if period != month else period + '-01')
            key = month, channel, metric
            day = period, channel, metric
            if day in seen or key in monthly_totals:
                raise ValueError
            seen.add(day)
            record = months.setdefault(month, {}).setdefault(channel, {})
            if period == month:
                if metric in record:
                    raise ValueError
                monthly_totals.add(key)
            elif metric in {'monthly_users', 'returning_users'}:
                raise ValueError
            record[metric] = record.get(metric, 0) + int(value)
    except csv.Error:
        raise ValueError from None
    return {'state': 'ok', 'rows': len(seen), 'months': months}


# Expected policy at the 2026-12-20 review. A mismatch never changes the daemon.
EXPECTED = {
    'hold': True,
    'writing': [{'model': 'astra63', 'effort': 'medium'}],
    'review': [{'model': 'neon', 'effort': 'medium'}],
    'reviewFallback': [],
    'reviewOnQuota': 'wait',
    'audit': {
        'everyMergedPrs': 10,
        'alternate': [{'model': 'astra63', 'effort': 'high'}, {'model': 'neon', 'effort': 'high'}],
        'neonQuotaFallback': [{'model': 'astra63', 'effort': 'high'}],
    },
}
HELD = {'design-review', 'build-review', 're-review', 'publish', 'merge', 'audit', 'audit-enqueue'}
STAGES = HELD | {'prepare', 'design', 'design-revise', 'build', 'review-fix', 'validate', 'commit', 'done', 'failed'}
OLD_MODEL = re.compile(r'\bqwen(?:-only|\s+is the only model|\s+re-?verification)|'
                       r'HANSET_COLLECT_MODEL_ONLY\s*(?:=|default\s+)\s*qwen', re.I)


def _directory(path):
    if not path.is_dir() or path.is_symlink():
        raise ValueError
    return path


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _active_head(queue, active, base):
    name = active.get('id')
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', name):
        raise ValueError
    tree = _directory(queue / 'worktrees') / name
    if not active.get('worktree') or Path(active['worktree']).absolute() != tree.absolute():
        return 'worktree_mismatch'
    git = tree / '.git'
    if tree.is_symlink() or git.is_symlink() or not (git.is_file() or git.is_dir()):
        return 'unavailable'
    try:
        head = subprocess.run(
            ['git', '--no-optional-locks', '-C', str(tree), 'rev-parse', '--verify', 'HEAD'],
            env={'PATH': os.defpath, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
                 'GIT_TERMINAL_PROMPT': '0'},
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            timeout=5, check=True, text=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return 'unavailable'
    if not re.fullmatch('[0-9a-f]{40}', head):
        return 'unavailable'
    return 'match' if head.startswith(base) else 'different'


def _audit_history(queue, status, active, every):
    # The daemon advances auditedThrough on both success and failure. Only a
    # finished task plus a report is evidence of completion. Do not read logs.
    done, failed, reports = (
        {path.name for path in _directory(queue / d).glob('audit-*.md')
         if not path.is_symlink() and path.is_file()}
        for d in ('done', 'failed', 'audits'))
    merged, attempted = status['mergedPrs'], status['auditedThrough']
    if not all(type(n) is int and 0 <= n < 1_000_000 for n in (merged, attempted)):
        raise ValueError
    if type(every) is not int or every < 1 or attempted > merged or attempted % every:
        raise ValueError
    counts = Counter()
    confirmed = 0
    for number in range(every, attempted + 1, every):
        filename = f'audit-{number:06d}.md'
        state = active['stage'] if active.get('kind') == 'audit' and active.get('auditAt') == number else None
        if state == 'failed' or filename in failed:
            counts['failed'] += 1
        elif (state == 'done' or filename in done) and filename in reports:
            counts['completed'] += 1
            if confirmed + every == number:
                confirmed = number
        else:
            counts['unknown'] += 1
    return {'attempted_through': attempted, 'confirmed_through': confirmed, 'merged_prs': merged,
            'due': merged >= attempted + every, 'outcomes': counts}


def daemon_audit(queue, policy_path, base):
    """Compare the current snapshot with the reviewed policy. Never resume it."""
    if policy_path.name != 'policy.json' or not re.fullmatch('[0-9a-f]{7,40}', base):
        raise ValueError
    policy = json.loads(_read(policy_path, 64_000), object_pairs_hook=_unique)
    status = json.loads(_read(_directory(queue) / 'status.json'), object_pairs_hook=_unique)
    if (not isinstance(policy, dict) or type(policy.get('hold')) is not bool
            or not isinstance(status, dict) or type(status.get('version')) is not int or status['version'] != 1):
        raise ValueError
    drift = sorted(k for k, expected in EXPECTED.items() if policy.get(k) != expected)
    active = status.get('active', {})
    if not isinstance(active, dict) or (active and active.get('stage') not in STAGES):
        raise ValueError
    tasks, stale = {}, {}
    priority_rank = None
    for folder in ('inbox', 'running'):
        paths = sorted(_directory(queue / folder).glob('*.md'))
        tasks[folder] = len(paths)
        stale[folder] = 0
        for rank, path in enumerate(paths, 1):
            stale[folder] += bool(OLD_MODEL.search(_read(path, 128_000)))
            if folder == 'inbox' and path.name.startswith('1218a-01-'):
                priority_rank = rank
    expected = [active.get('file')] if active else []
    running = sorted(path.name for path in (queue / 'running').glob('*.md'))
    history = _audit_history(queue, status, active, policy['audit']['everyMergedPrs'])
    return {'state': 'ok', 'hold': policy['hold'], 'policy_mismatch': drift, 'tasks': tasks,
            'active_stage': active.get('stage'), 'stage_held': policy['hold'] and active.get('stage') in HELD,
            'running_mismatch': running != expected, 'legacy_model_instructions': stale,
            'retry_ticket_rank': priority_rank, 'audit': history,
            'head_vs_base': _active_head(queue, active, base) if active else 'idle'}
