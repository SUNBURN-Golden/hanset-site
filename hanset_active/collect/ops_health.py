"""Read-only preflight, checkpoint and local release reconciliation.

No lock acquisition, package installation, credential loading, network probes,
scheduled actions or deployment. A local pointer is not proof of a live site.
"""
from collections import Counter
from datetime import datetime
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys

from hanset_active.config import REPO_ROOT
from hanset_active.preflight import environment
from hanset_active.util.timeutil import kst_now
from . import CollectError, runtime
from .config import ASTRA_MODELS
from .cron_install import FIELDS, valid_field
from .deepseek import model_only
from .diagnostic_db import ledger
from .handoff import Outbox, digest, kst_timestamp
from .private_io import json_bytes, read, read_json
from .promotion_policy import configured_policy
from .schedules import GRACE, JOBS

_ERRORS = (TypeError, ValueError, KeyError, OSError, AttributeError, RecursionError)
_SCHEMA = {
    'active': {'venues': {'venue_id', 'venue_key'}, 'gaps': {'venue_id', 'field', 'state'}},
    'runtime': {'extraction_retries': {'requested_url', 'reason', 'retry_at', 'content_hash'},
                'model_usage': {'provider', 'outcome', 'kind'}, 'provider_health': {'provider', 'outcome'}},
    'collector': {'receipts': {'receipt_id', 'binding_current'}, 'claims': {'claim_id', 'extraction_method'},
                  'fact_candidates': {'review_state'}, 'web_change_baselines': {'state'}},
    'twin': {'entities': {'entity_id'}, 'facts': {'fact_id', 'status'}},
}


def _database(name, path, clock):
    try:
        with ledger(path) as db:
            if db is None:
                return {'state': 'missing'}
            missing = [table for table, required in _SCHEMA[name].items() if not required.issubset(
                {r[1] for r in db.execute(f'PRAGMA table_info({table})')})]
            if missing:
                return {'state': 'incompatible', 'missing_or_incomplete': missing}
            result = {'state': 'ok'}
            if name == 'runtime':
                selected = model_only()
                if selected not in ('glm', 'codex'):
                    selected = 'deepseek'
                for provider in dict.fromkeys(('deepseek', selected)):
                    observed, fresh = runtime.health_observation(db, provider, clock)
                    result[provider] = ('unknown' if not observed else 'recheck_due' if not fresh
                                        else 'healthy' if observed == 'healthy' else 'held')
                result['diagnostic_columns'] = all(field in {row[1] for row in db.execute(
                    f'PRAGMA table_info({table})')} for table, field in (
                        ('model_usage', 'invalid_reason'), ('extraction_retries', 'retry_state')))
                model_filter = 'AND model IN (?,?)' if selected == 'codex' else ''
                params = (selected, *ASTRA_MODELS) if model_filter else (selected,)
                result['latest_100'] = dict(db.execute(f"""SELECT
                    CASE WHEN outcome IN ('ok','model_invalid','model_insufficient_balance',
                    'model_rate_limited','model_timeout','model_transport','model_auth','model_budget_exhausted','dispatched')
                    THEN outcome ELSE 'other' END AS bucket,count(*) FROM
                    (SELECT outcome FROM model_usage WHERE provider=? AND kind='completion' {model_filter}
                    ORDER BY attempt_id DESC LIMIT 100) GROUP BY bucket""", params))
            if name == 'collector':
                result['candidates'] = dict(db.execute("""SELECT review_state,count(*) FROM fact_candidates
                    WHERE review_state IN ('awaiting_review','needs_confirmation','evidence_hold')
                    GROUP BY review_state"""))
            return result
    except (sqlite3.Error, OSError):
        return {'state': 'unavailable'}


def _cron():
    # Never return command lines, environment assignments or process stderr.
    try:
        proc = subprocess.run(['crontab', '-l'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=3, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return {'state': 'unavailable'}
    if proc.returncode:
        return {'state': 'unavailable'}
    counts = dict.fromkeys((*JOBS, 'watchdog'), 0)
    for line in proc.stdout.splitlines():
        parts = line.split(b'#', 1)[0].split(None, 5)
        if len(parts) != 6 or not all(valid_field(v, *spec) for v, spec in zip(parts, FIELDS)):
            continue
        try:
            words = shlex.split(parts[-1].decode())
        except ValueError:
            continue
        if words and words[0] in ('env', '/usr/bin/env'):
            words.pop(0)
        while words and re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*=.*', words[0]):
            words.pop(0)
        if words and words[0] in ('bash', '/bin/bash', '/usr/bin/bash', 'sh', '/bin/sh'):
            words.pop(0)
        if not words:
            continue
        script = Path(words[0]).name
        if script == 'collect_watchdog.sh':
            counts['watchdog'] += 1
        for name, job in JOBS.items():
            if script != job.script:
                continue
            if script == 'run_collect_cron.sh':
                arg = words[1] if len(words) > 1 else ''
                if arg and arg not in ('wide', 'web') and not arg.startswith(('>', '2>')):
                    continue
                if (arg == 'wide') != (name == 'wide_collect'):
                    continue
            counts[name] += 1
    return {'state': 'ok' if all(n == 1 for n in counts.values()) else 'check_entries', 'entries': counts}


def _checkpoint(root, name, now):
    """Check recoverability without taking locks or exposing a request."""
    path = root / 'stamps' / f'{name}.completion.json'
    try:
        try:
            saved = read_json(path)
        except FileNotFoundError:
            return 'absent'
        slot = kst_timestamp(saved['slot'])
        completed = kst_timestamp(saved['completed_at'])
        if (name not in ('wide_collect', 'daily_collect') or JOBS[name].latest(slot) != slot
                or not slot <= completed <= now):
            return 'invalid'
        request = saved['request']
        if request is None:
            return 'stamp_only'
        outbox = Outbox(root)
        outbox.validate_request(request)
        if (request['slot'] != saved['slot'] or request.get('job', 'wide_collect') != name
                or outbox.verify_generation(request['generation_digest']) != request['change_ids']):
            return 'invalid'
        try:
            exposed = read(outbox.requests / (request['request_id'] + '.json'))
        except FileNotFoundError:
            return 'unexposed' if outbox.ready() else 'readiness_required'
        return 'already_exposed' if exposed == json_bytes(request) else 'request_conflict'
    except _ERRORS:
        return 'invalid'


def _schedule(root, now):
    result = {}
    for name, job in JOBS.items():
        row = {}
        slot = job.latest(now)
        for extension in ('ok', 'attempt'):
            try:
                stamp = kst_timestamp(read(root / 'stamps' / f'{name}.{extension}').decode().strip())
                if stamp > now or (extension == 'attempt' and job.latest(stamp) != stamp):
                    raise ValueError
                row[extension] = stamp.isoformat()
            except FileNotFoundError:
                row[extension] = None
            except _ERRORS:
                row[extension] = 'invalid'
        row['state'] = ('invalid_stamp' if 'invalid' in row.values()
                        else 'success' if (row['ok'] or '') >= slot.isoformat()
                        else 'attempt_without_success' if (row['attempt'] or '') >= slot.isoformat()
                        else 'grace' if now - slot <= GRACE else 'missing_run')
        row['checkpoint'] = _checkpoint(root, name, now)
        row['checkpoint_pending'] = row['checkpoint'] != 'absent'
        result[name] = row
    return result


def _receipts(outbox, release_id):
    attempts, deployed, invalid = {}, set(), 0
    pending, terminal, processed, replay = set(), set(), {}, set()
    for path in sorted(outbox.receipts.glob('*/*/*.json')):
        try:
            receipt = read_json(path)
            rid, status = receipt['request_id'], receipt['status']
            if not digest(rid) or path.parent.name != rid or receipt['schema_version'] != 1:
                raise ValueError
            request = read_json(outbox.requests / (rid + '.json'))
            outbox.validate_request(request)
            if (request['request_id'] != rid or request['generation_digest'] != receipt['generation_digest']
                    or kst_timestamp(receipt['completed_at']) > kst_timestamp(receipt['recorded_at'])):
                raise ValueError
            if status == 'pending':
                pending.add(rid)
                continue
            if status == 'no_change':
                terminal.add(rid)
                continue
            attempt = receipt['deployment_attempt_id']
            if status not in ('failed', 'deployed') or not isinstance(attempt, str) or not attempt:
                raise ValueError
            key = (status, receipt['completed_at'], receipt.get('release_id'))
            if status == 'deployed' and not digest(key[2]):
                raise ValueError
            if attempts.setdefault(attempt, key) != key:
                raise ValueError
            terminal.add(rid)
            if status == 'deployed':
                deployed.add(key[2])
                for change in request['change_ids']:
                    if processed.setdefault(change, attempt) != attempt:
                        replay.add(change)
        except _ERRORS:
            invalid += 1
    return {'attempts': Counter(item[0] for item in attempts.values()), 'invalid_receipts': invalid,
            'pending_without_terminal': len(pending - terminal), 'repeated_deployed_changes': len(replay),
            'baseline_has_automatic_receipt': release_id in deployed}


def _release(outbox, rid, rm):
    if not digest(rid):
        raise ValueError
    path = outbox.root / 'releases' / rid / 'release.json'
    if any(p.is_symlink() for p in path.parents):
        raise ValueError
    record = read_json(path)
    if (type(record['schema_version']) is not int or record['schema_version'] != 1
            or rm.digest(rm.canonical(record)) != rid):
        raise ValueError
    manifest = rm.validate_manifest(record['manifest'])
    if any(re.search(r'[\\\x00-\x1f]', name) for name in manifest['artifacts']):
        raise ValueError
    return kst_timestamp(record['created_at']), manifest


def pending_state(outbox, baseline, rm):
    # Inspect the same release and confirmation binding as the publisher.
    # Never call its constructor, which creates operational directories.
    path = outbox.root / 'pending.json'
    try:
        if any(p.is_symlink() for p in path.parents):
            raise ValueError
        if not path.exists() and not path.is_symlink():
            return {'state': 'absent'}
        pending = read_json(path)
        rid, previous = pending['release_id'], pending['previous_id']
        phase, attempt = pending['phase'], pending['attempt']
        requests = pending['requests']
        if (type(pending['schema_version']) is not int or pending['schema_version'] != 1
                or not digest(previous) or not digest(rid)
                or not re.fullmatch('[0-9a-f]{32}', attempt)
                or phase not in ('waiting', 'confirmed', 'failed')
                or not isinstance(requests, list) or not requests):
            raise ValueError
        if phase != 'waiting':
            kst_timestamp(pending['completed_at'])
        if phase == 'failed' and pending['reason'] not in ('deploy_failed_before_upload', 'reconciled_previous'):
            raise ValueError
        for request in requests:
            outbox.validate_request(request)
        _, manifest = _release(outbox, rid, rm)
        bound = {'schema_version': 1, 'release_id': rid,
                 'manifest_sha256': rm.digest(rm.canonical(manifest))}
        folder = outbox.root / 'attempts' / attempt
        marker, receipt = folder / 'upload-started.json', folder / 'confirmed.json'
        if marker.exists() and receipt.exists() and (
                read_json(marker) == {**bound, 'outcome': 'upload_started'}
                and read_json(receipt) == {**bound, 'outcome': 'confirmed'}):
            state = 'confirmed_receipt'
        elif not marker.exists() and not receipt.exists() and phase != 'confirmed':
            state = 'no_upload_evidence'
        else:
            state = 'uncertain'
        return {'state': state, 'phase': phase, 'requests': len(requests),
                'baseline_related': baseline in (rid, previous)}
    except (*_ERRORS, rm.GateError):
        return {'state': 'invalid'}


def release_module():
    sys.path.insert(0, str(REPO_ROOT / 'site'))
    try:
        import release_manifest as rm
    finally:
        sys.path.pop(0)
    return rm


def managed_release(outbox, rm):
    path = outbox.root / 'last-deployed.json'
    if any(p.is_symlink() for p in path.parents):
        raise ValueError
    pointer = read_json(path)
    rid = pointer['release_id']
    if type(pointer['schema_version']) is not int or pointer['schema_version'] != 1 or not digest(rid):
        raise ValueError
    created, manifest = _release(outbox, rid, rm)
    return rid, created, manifest


def artifact_stamp(tag):
    if not isinstance(tag, str) or not re.fullmatch(r'[0-9]{8}-[0-9]{6}', tag):
        raise ValueError
    return datetime.strptime(tag, '%Y%m%d-%H%M%S')


def uploaded_static(root):
    uploads = root / 'release-artifacts'
    if uploads.is_symlink():
        raise ValueError
    pointer = Path(read(uploads / 'LAST_UPLOADED').decode().strip())
    tag = pointer.parent.name
    artifact_stamp(tag)
    home = pointer / 'index.html'
    if (pointer != uploads / tag / 'static' or any(p.is_symlink() for p in (pointer.parent, pointer, home))
            or not home.is_file() or not home.stat().st_size):
        raise ValueError
    return pointer


def deployments(root):
    rm = release_module()
    outbox = Outbox(root)
    result = {'state': 'ok', 'pending_release': (outbox.root / 'pending.json').exists()}
    release_id = manifest = None
    try:
        release_id, created, manifest = managed_release(outbox, rm)
        result['baseline'] = {'state': 'verified', 'created_at': created.isoformat(),
                              'pages': manifest['page_count'], 'venues': manifest['venue_count']}
    except FileNotFoundError:
        result['baseline'] = {'state': 'missing'}
    except (*_ERRORS, rm.GateError):
        result['baseline'] = {'state': 'invalid'}
    try:
        pointer = uploaded_static(root)
        result['artifact'] = {'state': 'present', 'stamp': artifact_stamp(pointer.parent.name).isoformat()}
        if manifest:
            files = manifest['artifacts']
            different = sum(1 for name, info in files.items() if not _matches(pointer, name, info, rm))
            extra = sum(1 for p in pointer.rglob('*') if p.is_file() and p.relative_to(pointer).as_posix() not in files)
            result['artifact'].update(different_or_missing=different, extra_files=extra,
                                      matches_baseline=not (different or extra))
    except FileNotFoundError:
        result['artifact'] = {'state': 'missing'}
    except _ERRORS:
        result['artifact'] = {'state': 'invalid'}
    result['pending'] = pending_state(outbox, release_id, rm)
    result['automatic'] = _receipts(outbox, release_id)
    return result


def _matches(root, name, info, rm):
    path = root / name
    if (path.suffix.lower() in ('.env', '.key', '.pem') or path.name == 'auth.json'
            or any(p.is_symlink() for p in (path, *path.parents)) or not path.is_file()):
        return False
    return path.stat().st_size == info['bytes'] and rm.digest(read(path)) == info['sha256']


def health(settings, clock=None):
    now, root = kst_now(clock), settings.data_dir.parent
    paths = {'active': settings.active_dir / 'active.sqlite3',
             'runtime': settings.active_dir / 'collect-runtime.sqlite3',
             'collector': settings.data_dir / 'collector.sqlite3',
             'twin': settings.twin_dir / 'twin.sqlite3'}
    try:
        policy = configured_policy(settings, today=now.date())
        policy_status = 'absent' if policy is None else 'present' if policy['approvals'] else 'empty'
    except CollectError:
        policy_status = 'invalid'
    return {'state': 'ok', 'as_of': now.isoformat(), 'cron': _cron(), 'jobs': _schedule(root, now),
            **environment(), 'model_only': model_only(), 'deepseek_only': model_only() == 'deepseek',
            'databases': {name: _database(name, path, clock) for name, path in paths.items()},
            'promotion_policy': policy_status, 'publication_ready': Outbox(root).ready(),
            'deployments': deployments(root)}
