"""Durable review-export handoff to the external operations publisher."""
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import sqlite3
from contextlib import closing

from ..util.timeutil import KST
from .change_feeds import ARTIFACTS, manifest_status, sha
from .changes import HEX
from .private_io import directory, json_bytes, read, read_json, replace, sync_directory
from .promotion import timestamp

VERSION = 1
TERMINAL = {'deployed', 'failed'}
ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError)


def digest(value):
    return isinstance(value, str) and bool(HEX.fullmatch(value))


def kst_timestamp(value):
    parsed = timestamp(value)
    if parsed is None or parsed.utcoffset() != KST.utcoffset(None):
        raise ValueError('publication_timestamp_invalid')
    return parsed


class Outbox:
    def __init__(self, root, *, collector=None, active=None):
        self.active = active or root / 'active'
        self.collector = collector or root / 'ig'
        self.root = root / 'publication' / 'v1'
        self.generations = self.root / 'generations'
        self.requests = self.root / 'requests'
        self.receipts = self.root / 'receipts'

    def ready(self):
        try:
            row = read_json(self.root / 'readiness.json')
            return (type(row['schema_version']) is int and row['schema_version'] == VERSION
                    and isinstance(row['consumer_version'], str) and bool(row['consumer_version'].strip())
                    and row['non_publishing_check'] == 'passed'
                    and timestamp(row['confirmed_at']) is not None)
        except ERRORS:
            return False

    @staticmethod
    def request(slot, generation, ids, *, job='wide_collect'):
        slot = slot.astimezone(KST).isoformat()
        request_id = sha(json_bytes([job, slot, generation]))
        row = {'schema_version': VERSION, 'request_id': request_id, 'slot': slot,
               'generation_digest': generation, 'change_ids': ids}
        if job != 'wide_collect':
            row['job'] = job
        return row

    def prepare(self, export_dir, result, slot, *, job='wide_collect'):
        """Verify and freeze the export before recording collection completion."""
        if result.get('reason') == 'no_events':
            return None
        if result.get('reason') != 'ok':
            raise ValueError('export_incomplete')
        verified = manifest_status(export_dir, expected_watermark=result['event_watermark'])
        generation = verified.get('manifest_sha256')
        if verified['state'] != 'ok' or generation != result.get('manifest_sha256'):
            raise ValueError('export_invalid')
        self._stage_generation(export_dir / 'official-web-changes', generation)
        ids = self.verify_generation(generation)
        if not ids:
            return None
        request = self.request(slot, generation, ids, job=job)
        if not self.current(request, register=True):
            raise ValueError('publication_revoked')
        from .source_metrics import count
        count('publication')
        return request

    def current(self, request, *, register=False):
        from .diagnostic_db import ledger, LedgerConnection
        from .revocations import request_live, available
        path = self.collector / 'collector.sqlite3'
        try:
            if register and path.is_file() and not path.is_symlink():
                with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=1, factory=LedgerConnection)) as db, db:
                    db.audit_dir = self.active
                    db.row_factory = sqlite3.Row
                    db.execute('BEGIN IMMEDIATE')
                    if not available(db):
                        raise ValueError('publication_check_unavailable')
                    return request_live(db, request, register=True)
            with ledger(path) as db:
                if db is None or not available(db):
                    raise ValueError('publication_check_unavailable')
                db.audit_dir = self.active
                return request_live(db, request)
        except (sqlite3.Error, OSError, KeyError, ValueError, TypeError):
            raise ValueError('publication_check_unavailable') from None

    def _stage_generation(self, source, generation):
        directory(self.generations)
        final = self.generations / generation
        if final.exists():
            sync_directory(self.generations)
            return
        with tempfile.TemporaryDirectory(dir=self.generations) as temporary:
            staging = Path(temporary)
            manifest_data = read(source / 'manifest.json')
            if sha(manifest_data) != generation:
                raise ValueError('manifest_changed')
            for entry in json.loads(manifest_data)['artifacts']:
                data = read(source / entry['name'])
                if len(data) != entry['bytes'] or sha(data) != entry['sha256']:
                    raise ValueError('artifact_invalid')
                replace(staging / entry['name'], data)
            replace(staging / 'manifest.json', manifest_data)
            os.rename(staging, final)
            sync_directory(self.generations)

    def verify_generation(self, generation):
        if not digest(generation):
            raise ValueError('manifest_invalid')
        final = self.generations / generation
        if final.is_symlink():
            raise ValueError('unsafe_generation')
        data = read(final / 'manifest.json')
        if sha(data) != generation:
            raise ValueError('manifest_invalid')
        manifest = json.loads(data)
        artifacts = manifest['artifacts']
        if (manifest['schema_version'] != VERSION or manifest['rights'] != 'internal_review_only'
                or manifest['auto_publish_to_site'] is not False
                or sorted(entry['name'] for entry in artifacts) != sorted(ARTIFACTS)):
            raise ValueError('manifest_invalid')
        contents = {}
        for entry in artifacts:
            data = read(final / entry['name'])
            if len(data) != entry['bytes'] or sha(data) != entry['sha256']:
                raise ValueError('artifact_invalid')
            contents[entry['name']] = data
        ids = {cid for row in json.loads(contents[ARTIFACTS[1]])['candidates']
               for cid in row['latest_change_ids']}
        if not all(map(digest, ids)):
            raise ValueError('change_id_invalid')
        return sorted(ids)

    def validate_request(self, request):
        slot = kst_timestamp(request['slot'])
        generation = request['generation_digest']
        ids = request['change_ids']
        job = request.get('job', 'wide_collect')
        if (job not in ('wide_collect', 'daily_collect') or not digest(generation) or not isinstance(ids, list) or not ids
                or not all(map(digest, ids)) or ids != sorted(set(ids))
                or request != self.request(slot, generation, ids, job=job)):
            raise ValueError('request_invalid')

    def expose(self, request):
        self.validate_request(request)
        if self.verify_generation(request['generation_digest']) != request['change_ids']:
            raise ValueError('request_generation_mismatch')
        if not self.current(request, register=True):
            raise ValueError('publication_revoked')
        path = self.requests / (request['request_id'] + '.json')
        data = json_bytes(request)
        # All writes to this outbox are made under their scheduled job lock; the request ID includes the job.
        try:
            existing = read(path)
        except FileNotFoundError:
            replace(path, data)
        else:
            if existing != data:
                raise ValueError('request_conflict')
            sync_directory(self.requests)

    def _receipt_event(self, path, start, cutoff, *, include_no_change=False):
        row = read_json(path)
        status = row['status']
        if status == 'pending' or (status == 'no_change' and not include_no_change):
            return None
        # An invalid request has no validated identity to bind to an attempt.
        if status == 'failed' and row.get('reason') == 'request_invalid':
            return None
        completed = timestamp(row.get('completed_at'))
        recorded = timestamp(row.get('recorded_at'))
        if (status not in TERMINAL | {'no_change'} or completed is None
                or recorded is None or completed > recorded):
            raise ValueError('receipt_invalid')
        if not (start <= completed < cutoff and recorded < cutoff):
            return None
        request_id = row['request_id']
        if not digest(request_id) or request_id != path.parent.name:
            raise ValueError('receipt_invalid')
        request = read_json(self.requests / (request_id + '.json'))
        self.validate_request(request)
        if (row['schema_version'] != VERSION or request['request_id'] != request_id
                or row['generation_digest'] != request['generation_digest']):
            raise ValueError('receipt_invalid')
        attempt = None
        if status in TERMINAL:
            attempt = row['deployment_attempt_id']
            if not isinstance(attempt, str) or not 0 < len(attempt) <= 200:
                raise ValueError('receipt_invalid')
        return attempt, status, completed

    def terminal_attempts(self, start, cutoff):
        """Read receipt records only. A missing or pending receipt has no count."""
        attempts = {}
        for path in sorted((self.receipts / start.astimezone(KST).date().isoformat()).glob('*/*.json')):
            event = self._receipt_event(path, start, cutoff)
            if event is None:
                continue
            attempt_id, status, completed = event
            value = (status, completed)
            if attempts.setdefault(attempt_id, value) != value:
                raise ValueError('receipt_conflict')
        return [status for status, _ in attempts.values()]

    def latest_outcome(self, cutoff):
        """Find the latest bound receipt, including earlier completion dates."""
        for folder in sorted(self.receipts.glob('????-??-??'), reverse=True):
            try:
                start = datetime.strptime(folder.name, '%Y-%m-%d').replace(tzinfo=KST)
            except ValueError:
                continue
            if start >= cutoff or folder.is_symlink():
                continue
            events = {}
            for path in folder.glob('*/*.json'):
                try:
                    if path.parent.is_symlink():
                        continue
                    event = self._receipt_event(path, start, cutoff, include_no_change=True)
                    if event is None:
                        continue
                    attempt, status, completed = event
                    completed = completed.astimezone(KST)
                    if completed.date() != start.date():
                        continue
                    key = attempt or path
                    value = (completed, status)
                    if events.setdefault(key, value) != value:
                        events[key] = None  # conflicting historical evidence
                except (*ERRORS, RecursionError, OverflowError):
                    continue
            latest = max(filter(None, events.values()), default=None)
            if latest:
                return latest
        return None
