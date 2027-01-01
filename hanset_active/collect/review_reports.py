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
    'manual': {'contracts', 'renewals', 'revenue_krw', 'refunds_krw', 'published',
               'valid_partnership_inquiries', 'proposals_sent'},
}

# Derived ratios (view/reaction metrics) computed only when the same
# source, channel and exact observation-period set exist for both operands.
# Contract/revenue attribution never enters rates: manual has no rate pairs.
RATES = {
    'search_console': {'ctr': ('clicks', 'impressions')},
    'newsletter':     {'ctr': ('clicks', 'sent')},
    'instagram': {
        'saves_rate':               ('saves', 'impressions'),
        'shares_rate':              ('shares', 'impressions'),
        'profile_link_clicks_rate': ('profile_link_clicks', 'impressions'),
    },
    'youtube':        {'shares_rate': ('shares', 'views')},
}

# Non-overlapping public-report sections. Each metric belongs to exactly one
# section; the value 0 is a real observation, not a missing value.
SECTIONS = {
    'venues':              {'site':           ('published',)},
    'search':              {'search_console': ('clicks', 'impressions')},
    'social':              {'instagram':      ('saves', 'shares', 'profile_link_clicks', 'impressions')},
    'inquiries_contracts': {'manual':         ('contracts', 'renewals', 'revenue_krw', 'refunds_krw',
                                               'valid_partnership_inquiries', 'proposals_sent')},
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

    Beyond the raw ``months`` totals (0 preserved, missing stays absent) the
    result adds ``rates`` (derived ratios: null on missing operand, zero
    denominator, or mismatched observation-period sets — a monthly total never
    mixes with daily counts, nor different days with each other) and
    ``sections`` (non-overlapping view/search/social/inquiry buckets). No
    tracker, ad, affiliate link, or contact text is accepted anywhere.
    """
    if path.suffix != '.csv':
        raise ValueError
    rows = csv.reader(io.StringIO(_read(path), newline=''), strict=True)
    seen, monthly_totals, months, periods = set(), set(), {}, {}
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
            periods.setdefault(key, set()).add(period)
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
    return {'state': 'ok', 'rows': len(seen), 'months': months,
            'rates': _rates(months, periods), 'sections': _sections(months)}


def _rates(months, periods):
    """Derived ratios per month/channel.

    A ratio is emitted only when at least one operand exists; it is ``null``
    when either operand is missing, the two operands were observed over
    different period sets (monthly vs daily, or different days), or the
    denominator is zero. A real zero numerator with a positive denominator
    yields ``0.0``.
    """
    rates = {}
    for month, channels in months.items():
        for channel, pairs in RATES.items():
            record = channels.get(channel)
            if record is None:
                continue
            for name, (num_m, den_m) in pairs.items():
                num = record.get(num_m)
                den = record.get(den_m)
                if num is None and den is None:
                    continue
                if (num is None or den is None
                        or periods[(month, channel, num_m)] != periods[(month, channel, den_m)]
                        or den == 0):
                    value = None
                else:
                    value = round(num / den, 6)
                rates.setdefault(month, {}).setdefault(channel, {})[name] = value
    return rates


def _sections(months):
    """Bucket each observed metric into exactly one public-report section.

    Empty sections and channels are omitted; a value of 0 is kept.
    """
    sections = {}
    for month, channels in months.items():
        month_sections = {}
        for section, channel_metrics in SECTIONS.items():
            section_record = {}
            for channel, metrics in channel_metrics.items():
                record = channels.get(channel)
                if record is None:
                    continue
                channel_record = {metric: record[metric] for metric in metrics if metric in record}
                if channel_record:
                    section_record[channel] = channel_record
            if section_record:
                month_sections[section] = section_record
        if month_sections:
            sections[month] = month_sections
    return sections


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

# Canonical stage aliases (role, not model), the v2 baseline schema, and the
# bounded result vocabulary for per-stage execution records.
CANONICAL_STAGES = ('design', 'writing', 'design-review', 'build-review', 'audit')
REVIEW_STAGES = ('design-review', 'build-review', 'audit')
MODEL_ID = {
    'astra63': 'gpt-6.3-astra',
    'astra': 'gpt-6.3-astra',
    'gpt-6.3-astra': 'gpt-6.3-astra',
    'neon': 'neon',
    'qwen4-max-preview': 'qwen4-max-preview',
    'deepseek-flash': 'deepseek-flash',
    'deepseek-v4-pro': 'deepseek-v4-pro',
    'glm-5.3-flash': 'glm-5.3-flash',
}
RESULT_CODES = frozenset({
    'pass', 'fail', 'timeout', 'skipped_required_test', 'commit_changed',
    'provider_unavailable', 'model_mismatch',
})


def parse_model(value):
    """Split a possibly-combined model token into (model_id, effort_or_None).

    Alias resolution only. For a legacy token encoding both, split at the last
    ``-`` only when the prefix is a known model id; otherwise the whole token
    is the model id and effort is None.
    """
    if not isinstance(value, str):
        return None, None
    token = value.strip()
    if token in MODEL_ID:
        return MODEL_ID[token], None
    if '-' in token:
        prefix, suffix = token.rsplit('-', 1)
        if prefix in MODEL_ID:
            return MODEL_ID[prefix], suffix
    return token, None


def normalize_model(value):
    return parse_model(value)[0]


def _project_spec(spec):
    if not isinstance(spec, dict):
        raise ValueError
    model, effort = spec.get('model'), spec.get('effort')
    return {'model': normalize_model(model) if isinstance(model, str) else None,
            'effort': effort if isinstance(effort, str) else None}


def _legacy_entry(policy, key):
    entries = policy.get(key)
    if not isinstance(entries, list) or not entries:
        return {'model': None, 'effort': None}
    return _project_spec(entries[0])


def project_policy(policy):
    """Normalize v1/legacy and v2 live-policy shapes into the canonical form.

    Returns ``{'hold': bool, 'stages': {stage: {'model': id|None, 'effort':
    str|None}}, 'audit_every_merged_prs': int}``. Raises ValueError when the
    hold flag or audit cadence is missing/invalid.
    """
    if type(policy.get('hold')) is not bool:
        raise ValueError
    if isinstance(policy.get('stages'), dict):
        stages = {}
        for stage in CANONICAL_STAGES:
            spec = policy['stages'].get(stage)
            stages[stage] = _project_spec(spec) if spec is not None else {'model': None, 'effort': None}
        every = policy.get('audit_every_merged_prs')
    else:
        audit = policy.get('audit', {})
        if not isinstance(audit, dict):
            raise ValueError
        alternate = audit.get('alternate')
        audit_entry = alternate[0] if isinstance(alternate, list) and alternate else None
        stages = {
            'design': {'model': None, 'effort': None},
            'writing': _legacy_entry(policy, 'writing'),
            'design-review': _legacy_entry(policy, 'review'),
            'build-review': _legacy_entry(policy, 'review'),
            'audit': _project_spec(audit_entry) if audit_entry is not None else {'model': None, 'effort': None},
        }
        every = audit.get('everyMergedPrs')
    if type(every) is not int or every < 1:
        raise ValueError
    return {'hold': policy['hold'], 'stages': stages, 'audit_every_merged_prs': every}


def _aspect_status(expected, actual):
    if expected == actual:
        return 'match'
    if expected['model'] is None or expected['effort'] is None:
        return 'unknown'
    if actual['model'] != expected['model']:
        return 'model_mismatch'
    return 'effort_mismatch'


def _projected_diff(baseline, snapshot):
    return {
        'hold': baseline['hold'] != snapshot['hold'],
        'stages': {
            stage: {'expected': baseline['stages'][stage], 'actual': snapshot['stages'][stage]}
            for stage in CANONICAL_STAGES
            if snapshot['stages'][stage] != baseline['stages'][stage]
        },
    }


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
        return 'unavailable', None
    tree = _directory(queue / 'worktrees') / name
    if not active.get('worktree') or Path(active['worktree']).absolute() != tree.absolute():
        return 'worktree_mismatch', None
    git = tree / '.git'
    if tree.is_symlink() or git.is_symlink() or not (git.is_file() or git.is_dir()):
        return 'unavailable', None
    try:
        head = subprocess.run(
            ['git', '--no-optional-locks', '-C', str(tree), 'rev-parse', '--verify', 'HEAD'],
            env={'PATH': os.defpath, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
                 'GIT_TERMINAL_PROMPT': '0'},
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            timeout=5, check=True, text=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return 'unavailable', None
    if not re.fullmatch('[0-9a-f]{40}', head):
        return 'unavailable', None
    return ('match' if head.startswith(base) else 'different'), head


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


def _read_baseline(path):
    if Path(path).suffix != '.json':
        raise ValueError
    data = json.loads(_read(Path(path), 64_000), object_pairs_hook=_unique)
    if not isinstance(data, dict) or data.get('baseline_version') != 2:
        raise ValueError
    return project_policy(data)


def _read_stages(path, explicit):
    """Parse the stage evidence file into ``(records, poison)``.

    ``records`` is a list of ``(index, record)`` for lines whose ``task`` is a
    string and whose ``stage`` is a canonical alias. Other fields may be absent
    and are resolved fail-closed by ``_verify_stage``. ``poison`` maps a
    ``(task, stage)`` key (or ``None`` for a line that cannot be attributed) to
    the file index of the latest malformed line, so a trailing/partial append
    can never let an earlier pass stand as the latest record.
    """
    if path.suffix != '.jsonl':
        raise ValueError
    if not explicit and not path.exists():
        return [], {}
    records = []
    poison = {}
    for index, line in enumerate(_read(path).splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            poison[None] = index
            continue
        if not isinstance(record, dict):
            poison[None] = index
            continue
        task, stage = record.get('task'), record.get('stage')
        if not isinstance(task, str):
            poison[None] = index
            continue
        if not isinstance(stage, str):
            for name in CANONICAL_STAGES:
                poison[(task, name)] = index
            continue
        if stage not in CANONICAL_STAGES:
            continue
        records.append((index, record))
    return records, poison


def _stage_records(records):
    def order(pair):
        index, record = pair
        finished = record.get('finished_at')
        return (finished if isinstance(finished, str) else '', index)
    ordered = sorted(records, key=order)
    latest, latest_index, history = {}, {}, {}
    for index, record in ordered:
        key = (record.get('task'), record.get('stage'))
        latest[key] = record
        latest_index[key] = index
        history.setdefault(key, []).append(record)
    return latest, latest_index, history


def _field_str(record, key):
    value = record.get(key)
    return value if isinstance(value, str) else None


def _result_code(record):
    result = _field_str(record, 'result')
    if result == 'pass':
        return 'pass'
    return result if result in RESULT_CODES else 'unknown'


def _conditions_changed(prior, record):
    if normalize_model(_field_str(prior, 'model')) != normalize_model(_field_str(record, 'model')):
        return True
    return any(_field_str(prior, key) != _field_str(record, key)
               for key in ('base', 'head', 'effort', 'failure_reason'))


def _verify_stage(stage, record, writing_record, prior, expected, base, head_sha):
    model = normalize_model(_field_str(record, 'model'))
    effort = _field_str(record, 'effort')
    result = _result_code(record)
    rec_head = _field_str(record, 'head')
    rec_base = _field_str(record, 'base')
    info = {
        'model': model,
        'effort': effort,
        'result': result,
        'head_ok': bool(head_sha is not None and rec_head is not None and rec_head == head_sha),
        'base_ok': bool(rec_base and rec_base.startswith(base)),
        'session_distinct': None,
        'change_set_ok': None,
        'retry_condition_changed': None if prior is None else _conditions_changed(prior, record),
        'status': None,
    }
    if stage in REVIEW_STAGES:
        if writing_record is None:
            info['session_distinct'] = False
            info['change_set_ok'] = False
        else:
            record_session = _field_str(record, 'session')
            writing_session = _field_str(writing_record, 'session')
            writing_finished = _field_str(writing_record, 'finished_at')
            record_finished = _field_str(record, 'finished_at')
            info['session_distinct'] = bool(
                record_session and writing_session and record_session != writing_session
                and writing_finished and record_finished
                and writing_finished <= record_finished)
            record_change_set = _field_str(record, 'change_set')
            writing_change_set = _field_str(writing_record, 'change_set')
            info['change_set_ok'] = bool(record_change_set and writing_change_set
                                         and record_change_set == writing_change_set)
    if expected['model'] is None or expected['effort'] is None:
        status = 'unknown'
    elif model != expected['model']:
        status = 'model_mismatch'
    elif effort != expected['effort']:
        status = 'effort_mismatch'
    elif result != 'pass':
        status = 'failed:' + result
    elif not info['head_ok']:
        status = 'head_mismatch'
    elif not info['base_ok']:
        status = 'base_mismatch'
    elif stage in REVIEW_STAGES and not info['session_distinct']:
        status = 'session_not_split'
    elif stage in REVIEW_STAGES and not info['change_set_ok']:
        status = 'change_set_mismatch'
    elif prior is not None and not info['retry_condition_changed']:
        status = 'retry_unchanged'
    else:
        status = 'verified'
    info['status'] = status
    return info


def _effective_record(key, latest, latest_index, poison):
    record = latest.get(key)
    if record is None:
        return None
    if max(poison.get(None, -1), poison.get(key, -1)) > latest_index[key]:
        return None
    return record


def _reconcile(task_id, latest, latest_index, history, poison, expected_stages, base, head_sha):
    verification = {}
    writing_record = _effective_record((task_id, 'writing'), latest, latest_index, poison)
    for stage in CANONICAL_STAGES:
        key = (task_id, stage)
        record = _effective_record(key, latest, latest_index, poison)
        if record is None:
            verification[stage] = {
                'model': None, 'effort': None, 'result': None, 'status': 'unknown',
                'session_distinct': None, 'head_ok': False, 'base_ok': False,
                'change_set_ok': None, 'retry_condition_changed': None,
            }
            continue
        records = history.get(key, [])
        prior = records[-2] if len(records) >= 2 else None
        verification[stage] = _verify_stage(stage, record, writing_record, prior,
                                            expected_stages[stage], base, head_sha)
    return verification


def daemon_audit(queue, policy_path, base, *, baseline_path=None, stages_path=None, retry_ticket=False):
    """Compare the current snapshot with the reviewed policy. Never resume it."""
    if policy_path.name != 'policy.json' or not re.fullmatch('[0-9a-f]{7,40}', base):
        raise ValueError
    queue_dir = _directory(queue)
    policy = json.loads(_read(policy_path, 64_000), object_pairs_hook=_unique)
    status = json.loads(_read(queue_dir / 'status.json'), object_pairs_hook=_unique)
    if (not isinstance(policy, dict) or type(policy.get('hold')) is not bool
            or not isinstance(status, dict) or type(status.get('version')) is not int or status['version'] != 1):
        raise ValueError
    active = status.get('active', {})
    if not isinstance(active, dict) or (active and active.get('stage') not in STAGES):
        raise ValueError
    policy_proj = project_policy(policy)

    file_mode = baseline_path is not None
    if file_mode:
        baseline_file = Path(baseline_path)
        if baseline_file.resolve() == Path(policy_path).resolve():
            raise ValueError
        baseline_proj = _read_baseline(baseline_file)
    else:
        baseline_proj = None

    tasks, stale = {}, {}
    priority_rank = None
    for folder in ('inbox', 'running'):
        paths = sorted(_directory(queue_dir / folder).glob('*.md'))
        tasks[folder] = len(paths)
        stale[folder] = 0
        for rank, path in enumerate(paths, 1):
            stale[folder] += bool(OLD_MODEL.search(_read(path, 128_000)))
            if retry_ticket and folder == 'inbox' and path.name.startswith('1218a-01-'):
                priority_rank = rank
    expected = [active.get('file')] if active else []
    running = sorted(path.name for path in (queue_dir / 'running').glob('*.md'))
    history = _audit_history(queue_dir, status, active, policy_proj['audit_every_merged_prs'])
    head_vs_base, head_sha = _active_head(queue_dir, active, base) if active else ('idle', None)

    report = {
        'state': 'ok',
        'hold': policy['hold'],
        'baseline': 'file' if file_mode else 'snapshot',
        'baseline_version': 2 if file_mode else None,
        'tasks': tasks,
        'active_stage': active.get('stage'),
        'stage_held': policy['hold'] and active.get('stage') in HELD,
        'running_mismatch': running != expected,
        'legacy_model_instructions': stale,
        'audit': history,
        'head_vs_base': head_vs_base,
    }
    if retry_ticket:
        report['retry_ticket_rank'] = priority_rank

    if file_mode:
        report['policy_mismatch'] = []
        report['stage_config'] = {}
        for stage in CANONICAL_STAGES:
            expected_cfg = baseline_proj['stages'][stage]
            actual_cfg = policy_proj['stages'][stage]
            report['stage_config'][stage] = {
                'expected': expected_cfg, 'actual': actual_cfg,
                'status': _aspect_status(expected_cfg, actual_cfg),
            }
            if actual_cfg['model'] != expected_cfg['model']:
                report['policy_mismatch'].append(f'stages.{stage}.model')
            if actual_cfg['effort'] != expected_cfg['effort']:
                report['policy_mismatch'].append(f'stages.{stage}.effort')
        if policy_proj['audit_every_merged_prs'] != baseline_proj['audit_every_merged_prs']:
            report['policy_mismatch'].append('audit_every_merged_prs')
        report['policy_mismatch'].sort()
        report['hold_mismatch'] = policy_proj['hold'] != baseline_proj['hold']
        report['baseline_vs_snapshot'] = _projected_diff(baseline_proj, project_policy(EXPECTED))
        task_id = active.get('id')
        if active and isinstance(task_id, str):
            records, poison = _read_stages(
                Path(stages_path) if stages_path is not None else (queue_dir / 'stages.jsonl'),
                explicit=stages_path is not None)
            latest, latest_index, stage_history = _stage_records(records)
            report['stage_verification'] = _reconcile(task_id, latest, latest_index,
                                                      stage_history, poison,
                                                      baseline_proj['stages'], base, head_sha)
            report['verified_stages'] = sum(1 for item in report['stage_verification'].values()
                                            if item['status'] == 'verified')
            report['unverified_stages'] = len(CANONICAL_STAGES) - report['verified_stages']
        else:
            report['stage_verification'] = {}
            report['verified_stages'] = 0
            report['unverified_stages'] = 0
    else:
        report['policy_mismatch'] = sorted(k for k, expected in EXPECTED.items() if policy.get(k) != expected)
    return report
