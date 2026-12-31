"""Read-only preflight, checkpoint and local release reconciliation.

No lock acquisition, package installation, credential loading, network probes,
scheduled actions or deployment. A local pointer is not proof of a live site.
"""
from collections import Counter, defaultdict
import csv
from datetime import datetime
from io import StringIO
import json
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
from .config import ASTRA_MODELS, GLM_MODELS, configured_model
from .cron_install import FIELDS, valid_field
from .deepseek import model_only, strict_provider
from .diagnostic_db import ledger
from .handoff import Outbox, digest, kst_timestamp
from .plan import identity
from .private_io import json_bytes, read, read_json
from .promotion import timestamp
from .promotion_policy import configured_policy
from .schedules import GRACE, JOBS
from .targets import canonical_requested_url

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
                result['provider_expected'] = selected
                strict = strict_provider()
                result['provider_mismatch'] = bool(strict and model_only() != strict)
                try:
                    # Only consult the dynamic DeepSeek model when DeepSeek is
                    # actually selected; a bad HANSET_DEEPSEEK_MODEL must not
                    # null the ledger check for GLM/codex runs.
                    if selected == 'deepseek':
                        expected_models = {configured_model()}
                    elif selected == 'codex':
                        expected_models = set(ASTRA_MODELS)
                    else:
                        expected_models = GLM_MODELS
                except CollectError:
                    expected_models = None
                models = {m for (m,) in db.execute(
                    "SELECT DISTINCT model FROM (SELECT model FROM model_usage WHERE provider=? "
                    "AND kind='completion' ORDER BY attempt_id DESC LIMIT 100)", (selected,))}
                result['ledger_model_ok'] = None if expected_models is None or not models else models <= expected_models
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


def _release_record(outbox, rid, rm):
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
    kst_timestamp(record['created_at'])
    return record


def _release(outbox, rid, rm):
    record = _release_record(outbox, rid, rm)
    return kst_timestamp(record['created_at']), record['manifest']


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


def _read_runs(root, rm):
    """Read validated publish-run records; a trailing partial line is ignored."""
    path = root / 'publish' / 'runs.jsonl'
    if any(p.is_symlink() for p in (path, *path.parents)) or not path.is_file():
        return []
    try:
        lines = path.read_bytes().splitlines()
    except OSError:
        return []
    runs = []
    for line in lines:
        if not line.strip():
            continue
        try:
            runs.append(rm.validate_run(json.loads(line.decode('utf-8'))))
        except (ValueError, UnicodeError, json.JSONDecodeError, rm.GateError):
            continue
    return runs


def _runs_summary(runs, limit=20):
    recent = runs[-limit:]
    dispositions = Counter(r['disposition'] for r in runs)

    def external_calls(r):
        return (r.get('external') or {}).get('pytest', {}).get('calls') or 0

    def scope_match(r):
        external = r.get('external')
        if not external:
            return False
        repo_py = (r.get('environment_version') or {}).get('python')
        ext_py = (external.get('environment') or {}).get('python')
        return (r['stages']['pytest']['scope'] == external['pytest']['scope']
                and repo_py is not None and ext_py is not None and repo_py == ext_py)

    return {
        'count': len(runs),
        'dispositions': dict(dispositions),
        'lock_contention_count': dispositions.get('already_running', 0),
        'lock_contention_at': [r['lock_contention']['at'] for r in runs if r.get('lock_contention')],
        'pytest_repo_calls': sum(1 for r in runs if r['stages']['pytest']['status'] in ('ok', 'failed')),
        'pytest_external_calls': sum(external_calls(r) for r in runs),
        'pytest_scope_match': [scope_match(r) for r in recent],
        'stage_elapsed_ms': {stage: [r['stages'][stage]['elapsed_ms'] for r in recent]
                             for stage in ('build', 'pytest', 'seal', 'upload')},
        'lock_hold_ms': [r['stages']['wait']['lock_hold_ms'] for r in recent],
        'daemon_hold_ms': [r['stages']['wait']['daemon_hold_ms'] for r in recent],
    }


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
    runs = _read_runs(root, rm)
    result['recent_runs'] = runs[-20:]
    result['runs_summary'] = _runs_summary(runs)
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


def _publication_checks():
    # Import only pure generation/ledger validators. The CLI module adjusts
    # sys.path for script use. Never instantiate its operational Publication.
    original = sys.path[:]
    try:
        from scripts import auto_publish
        return auto_publish
    finally:
        sys.path[:] = original


def _safe_parents(path):
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError


def _slot_index(record):
    slots, seen = {}, set()
    for slot in record['managed_slots']:
        key = slot['slug'], slot['field']
        ids = slot['change_ids']
        if (key in slots or not isinstance(slot['key'], str) or not isinstance(ids, list)
                or not ids or ids != sorted(set(ids))
                or not all(map(digest, ids)) or seen.intersection(ids)
                or any(record['ledger']['changes'][cid]['disposition'] != 'deployed' for cid in ids)
                or not isinstance(slot['base'], dict) or not isinstance(slot['applied'], dict)):
            raise ValueError
        slots[key] = slot
        seen.update(ids)
    return slots


def _journal_matches(record, slot, name, kind, site):
    """Check this slot in the files the publisher actually rewrote.

    An older release may have different values for other slots. Unchanged
    files are absent from the journal, including on carried-forward releases.
    """
    journal = record['inputs']
    slug, field, key = slot['slug'], slot['field'], slot['key']
    applied = slot['applied']
    venue, row = {}, {}
    if change := journal.get('site/content/venues.json'):
        venues = json.loads(change['text'])
        if [n for n, v in venues.items() if not n.startswith('_') and v['slug'] == slug] != [name]:
            return False
        venue = venues[name]
        if venue['csv'] != kind:
            return False
    if change := journal.get(kind + '.csv'):
        rows = csv.DictReader(StringIO(change['text'].removeprefix('\ufeff'), newline=''), strict=True)
        if not rows.fieldnames or len(set(rows.fieldnames)) != len(rows.fieldnames):
            return False
        row, = (r for r in rows if r['name'] == name)
        # Match the builder's entry gates even for a carried slot whose
        # original checkout has since been replaced.
        confidence = row['confidence'].strip().lower()
        if kind == 'boxes':
            if (confidence not in ('verified', 'partial')
                    or (venue.get('status') and venue['status'] != confidence)):
                return False
        elif not confidence.startswith('high'):
            return False
        column = 'drop_in_price_krw' if kind == 'boxes' else 'price_krw'
        if field == 'price_day_pass' and row[column] != applied['amount']:
            return False
    if not site.is_korea_entry(row, venue):
        return False
    if field == 'closures':
        change = journal.get('site/content/closed_days.json')
        return change is None or json.loads(change['text'])[slug] == applied['closure']
    korean, english = applied['fact']
    position = None
    if change := journal.get('site/content/venues_en.json'):
        en = json.loads(change['text'])[slug]
        position, = (i for i, (label, _) in enumerate(en['facts']) if label == key)
        if (en.get('slug', slug) != slug or en.get('csv', kind) != kind
                or en['facts'][position] != english):
            return False
    if venue:
        if (venue['price_hours_evidence'][key] != applied['evidence']
                or korean not in venue['facts'] or (position is not None and venue['facts'][position] != korean)):
            return False
    return True


class PublicationProof:
    """Read the outbox for current transitions only. No readiness or upload actions."""

    def __init__(self, root, site, now, events):
        self.outbox = Outbox(root)
        self.site = site
        self.now, self.events = now, events
        self.rm = release_module()
        self.state = 'unknown'
        self.ready = None
        self.pending = 'unknown'
        self.requests = defaultdict(list)
        self.receipts = defaultdict(list)
        self.releases, self.slots, self.entries = {}, {}, {}
        self.current = None
        self.data_matches = False
        self.slots_known = False
        try:
            if not root.is_absolute() or '..' in root.parts or root == REPO_ROOT or REPO_ROOT in root.parents:
                raise ValueError
            base = self.outbox.root
            _safe_parents(base)
            if not base.exists():
                return
            for path in (self.outbox.requests, self.outbox.generations, self.outbox.receipts):
                _safe_parents(path)
            if (base / 'readiness.json').exists():
                self.ready = self.outbox.ready()
                if self.ready and kst_timestamp(read_json(base / 'readiness.json')['confirmed_at']) > now:
                    self.ready = None
            self.checks = _publication_checks()
            if (base / 'ledger.json').exists():
                self.entries = self.checks.validate_ledger(read_json(base / 'ledger.json'))['changes']
            if (base / 'last-deployed.json').exists():
                self.current, _, manifest = managed_release(self.outbox, self.rm)
                record = self._verified_release(self.current)
                if any(self.entries.get(cid) != entry for cid, entry in record['ledger']['changes'].items()):
                    raise ValueError
                self.slots = _slot_index(record)
                self.slots_known = True
                # The manifest covers selected public data. The publisher
                # also records the exact checkout bytes of each rewritten
                # file. A matching slot alone cannot reconcile a different
                # checkout with the release that is currently selected.
                self.data_matches = (
                    manifest['applied_data_sha256'] == self.rm.data_hash(site.DATA)
                    and all(self.rm.digest(read(site.DATA / name)) == revision['after']
                            for name, revision in record['inputs'].items()))
            self.pending = pending_state(self.outbox, self.current, self.rm)['state']
            if self.pending == 'invalid':
                raise ValueError
            self._index()
            self.state = 'ok'
        except (*_ERRORS, IndexError, ImportError, self.rm.GateError):
            self.state = 'invalid'

    def _verified_release(self, rid):
        if rid not in self.releases:
            record = _release_record(self.outbox, rid, self.rm)
            if kst_timestamp(record['created_at']) > self.now:
                raise ValueError
            self.checks.validate_ledger(record['ledger'])
            for name, revision in record['inputs'].items():
                if (name not in self.rm.PROJECTED_FILES or not digest(revision['before'])
                        or self.rm.digest(revision['text'].encode()) != revision['after']):
                    raise ValueError
            self.releases[rid] = record
        return self.releases[rid]

    def _index(self):
        if not self.events:
            return
        relevant = {}
        for path in sorted(self.outbox.requests.glob('*.json')):
            if not digest(path.stem):
                continue
            request = read_json(path)
            if self.events.keys().isdisjoint(request['change_ids']):
                continue
            self.outbox.validate_request(request)
            if path.stem != request['request_id'] or kst_timestamp(request['slot']) > self.now:
                raise ValueError
            candidates, proposals = self.checks.verified_artifacts(self.outbox, request)
            relevant[path.stem] = request
            for cid in self.events.keys() & candidates.keys():
                self.requests[cid].append((request, candidates[cid], proposals))
        attempts = {}
        for path in sorted(self.outbox.receipts.glob('*/*/*.json')):
            rid = path.parent.name
            if rid not in relevant:
                continue
            _safe_parents(path)
            receipt = read_json(path)
            status = receipt['status']
            completed = kst_timestamp(receipt['completed_at'])
            if (type(receipt['schema_version']) is not int or receipt['schema_version'] != 1
                    or receipt['request_id'] != rid or receipt['generation_digest'] != relevant[rid]['generation_digest']
                    or status not in ('pending', 'deployed', 'failed', 'no_change')
                    or completed.date().isoformat() != path.parent.parent.name
                    or not kst_timestamp(relevant[rid]['slot']) <= completed <= kst_timestamp(
                        receipt['recorded_at']) <= self.now):
                raise ValueError
            if status in ('failed', 'deployed'):
                attempt = receipt['deployment_attempt_id']
                binding = status, completed, receipt.get('release_id')
                if (not re.fullmatch('[0-9a-f]{32}', attempt)
                        or attempts.setdefault(attempt, binding) != binding):
                    raise ValueError
            self.receipts[rid].append(receipt)

    def _deployed(self, receipt, cid, entry):
        rid = receipt['release_id']
        record = self._verified_release(rid)
        if (record['ledger']['changes'].get(cid) != entry or entry['recorded_at'] != record['created_at']
                or kst_timestamp(record['created_at']) > kst_timestamp(receipt['completed_at'])):
            raise ValueError
        bound = self.checks.receipt_binding(rid, record['manifest'])
        folder = self.outbox.root / 'attempts' / receipt['deployment_attempt_id']
        _safe_parents(folder)
        for filename, outcome in (('upload-started', 'upload_started'), ('confirmed', 'confirmed')):
            if read_json(folder / (filename + '.json')) != {**bound, 'outcome': outcome}:
                raise ValueError
        return record

    def _proposal(self, event, slug, proposals):
        from . import change_feeds, changes
        for proposal in proposals:
            if event['change_id'] not in proposal['change_ids']:
                continue
            support = [self.events[cid] for cid in proposal['change_ids']]
            statements = ' · '.join(sorted({e['value'] for e in support}))
            if (proposal['action'] == 'update' and proposal['state'] == 'closure_notice'
                    and not proposal.get('review_reason') and proposal['source'] == 'Official page'
                    and proposal['site_slug'] == slug and identity(proposal) == identity(event)
                    and all(e['field'] == 'closures' and identity(e) == identity(event)
                            and changes.closure_state(e['value']) == 'closure_notice' for e in support)
                    and proposal['closed'] == statements and proposal['checked'] == max(e['checked'] for e in support)
                    and proposal['url'] == proposal['resolved_url'] == event['requested_url']):
                closure = {k: proposal[k] for k in ('closed', 'checked', 'url', 'source')}
                if until := change_feeds._until(statements):
                    closure['until'] = until
                return closure
        return None

    def outcome(self, event, slug, key, displayed, same, *, name, kind, verify=None):
        """A request receipt is batch-level evidence. Require the individual ledger entry."""
        if self.state != 'ok' or self.pending != 'absent':
            return 'unknown'
        try:
            return self._outcome(event, slug, key, displayed, same, name, kind, verify=verify)
        except (*_ERRORS, IndexError, csv.Error, self.rm.GateError):
            return 'unknown'

    def _transition(self, event):
        """Bind one current event to its own verified generation and terminal receipt."""
        cid, field = event['change_id'], event['field']
        entry = self.entries.get(cid)
        outcomes = set()
        for request, candidate, proposals in self.requests[cid]:
            rid = request['request_id']
            if entry and rid != entry['request_id']:
                continue
            urls = candidate['source_urls']
            if (identity(event) != identity(candidate) or field not in candidate['fields']
                    or not isinstance(urls, list) or event['requested_url'] not in urls
                    or not all(self.rm.web_host(url) and canonical_requested_url(url) == url for url in urls)
                    or (entry and request['generation_digest'] != entry['generation'])):
                raise ValueError
            records = self.receipts[rid]
            # A scheduled slot can precede extraction, but a deployment
            # cannot predate either the slot or the observed change.
            earliest = max(kst_timestamp(request['slot']), timestamp(event['observed_at']))
            if ((entry and kst_timestamp(entry['recorded_at']) < earliest)
                    or any(kst_timestamp(r['completed_at']) < earliest for r in records)):
                raise ValueError
            done = [r for r in records if r['status'] != 'pending']
            if not entry:
                if any(cid in slot['change_ids'] for slot in self.slots.values()):
                    raise ValueError
                if not records:
                    outcomes.add('pending')
                elif done and all(r['status'] == 'failed' for r in done):
                    outcomes.add('failed')
                else:
                    raise ValueError
                continue
            terminal, = [r for r in done if r['status'] in ('deployed', 'no_change')]
            if any(kst_timestamp(r['completed_at']) > kst_timestamp(terminal['completed_at']) for r in records):
                raise ValueError
            disposition = entry['disposition']
            if terminal['status'] == 'deployed':
                original = self._deployed(terminal, cid, entry)
                if not self.current or self.releases[self.current]['ledger']['changes'].get(cid) != entry:
                    raise ValueError
            elif entry['recorded_at'] != terminal['completed_at'] or disposition == 'deployed':
                raise ValueError
            if disposition != 'deployed':
                return disposition, None, None
            if candidate['review_reasons']:
                raise ValueError
            return disposition, original, proposals
        return (outcomes.pop() if len(outcomes) == 1 else 'unknown'), None, None

    def _outcome(self, event, slug, key, displayed, same, name, kind, *, verify=None):
        status, original, proposals = self._transition(event)
        if status != 'deployed':
            return status
        cid, field = event['change_id'], event['field']
        slot = self.slots[slug, field]
        current = self.releases[self.current]
        if (not same or not self.data_matches
                or not digest(original['manifest']['applied_data_sha256'])
                or kst_timestamp(original['created_at']) > kst_timestamp(current['created_at'])
                or cid not in slot['change_ids'] or slot['key'] != key or slot['applied'] != displayed
                or _slot_index(original).get((slug, field)) != slot):
            return 'unknown'
        for record in ([current] if original is current else [original, current]):
            artifact = record['manifest']['artifacts'][f'finder/{slug}/index.html']
            if (not artifact['bytes'] or artifact['sha256'] == self.rm.digest(b'')
                    or not _journal_matches(record, slot, name, kind, self.site)):
                return 'unknown'
        # The publisher can combine several sources into one slot. Every
        # member must support that field in the release that applied it.
        for other in slot['change_ids']:
            if other == cid:
                continue
            support = self.events[other]
            if (identity(support) != identity(event) or support['field'] != field
                    or support['requested_url'] != support['final_url']
                    or (field != 'closures' and (support['qualifier_key'] != event['qualifier_key']
                                                or support['new_comparison_key'] != event['new_comparison_key']))):
                return 'unknown'
            disposition, release, _ = self._transition(support)
            if disposition != 'deployed' or release != original:
                return 'unknown'
            if verify is not None and not verify(support):
                return 'unknown'
        if field == 'closures':
            if not displayed['closure'] or displayed['closure'] != self._proposal(event, slug, proposals):
                return 'unknown'
        else:
            evidence = displayed['evidence']
            if (not evidence or evidence['source_kind'] != 'official_page'
                    or evidence['source_url'] != event['requested_url'] or evidence['checked_on'] != event['checked']):
                return 'unknown'
        return 'reflected'
