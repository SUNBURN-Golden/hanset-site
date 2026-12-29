"""Read-only daily observations and durable, idempotent KST metrics lines."""
from contextlib import ExitStack, closing, contextmanager
from datetime import date, datetime, time, timedelta
import hashlib
import json
import os
import re
import sqlite3
import sys
from time import monotonic

from ..network_store import AUDIT_FILE
from ..search.budget import BudgetUnavailable, _read as read_tavily
from ..util.timeutil import KST, kst_now
from . import CollectError
from .handoff import Outbox, digest, kst_timestamp
from .ops_health import artifact_stamp, managed_release, pending_state, release_module, uploaded_static
from .plan import identity
from .private_io import Busy, json_bytes, lock, read, read_json, replace, sync_directory
from .promotion import DIAGNOSTIC_FIELDS, FIELD_COUNTS, FIELD_REASONS, assess, timestamp
from .promotion_ops import POLICY_ABSENT, automatic_policy, current_inventory, snapshot_assessment_inputs
from .promotion_policy import load_policy
from .runtime import PROVIDERS
from .store import RECONFIRM_FAILURES, reconfirm_counts, connect_readonly, read_claims, stored_candidates

CLOSE = time(23, 30)
LEGACY_PROVIDERS = ('deepseek', 'qwen')
PRE_GLM_PROVIDERS = (*LEGACY_PROVIDERS, 'codex')
LEGACY_INVENTORY = {'seeds_total', 'targets', 'facts_total', 'unverified_total', 'tavily_used'}
PRE_PROMOTION_INVENTORY = LEGACY_INVENTORY | {'seed_domains_total', 'seed_venues_total', 'fact_candidates_total'}
INVENTORY = PRE_PROMOTION_INVENTORY | {'claims_assessed_total', 'claims_eligible_total', 'new_candidates_if_promoted',
                                     'promotion_policy_absent', 'promotion_by_field'}
EVENTS = {'date', 'provider_calls', 'seeds_new', 'pages_fetched', 'claims_new', 'deploys', 'deploy_failures'}
LEGACY_KEYS = LEGACY_INVENTORY | EVENTS
PRE_PROMOTION_KEYS = PRE_PROMOTION_INVENTORY | EVENTS | {'seed_tavily_calls'}
PRE_RECONFIRM_KEYS = INVENTORY | EVENTS | {'seed_tavily_calls'}
RECONFIRM_KEYS = set(reconfirm_counts(None))
KEYS = PRE_RECONFIRM_KEYS | RECONFIRM_KEYS
SOURCE_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error, CollectError, BudgetUnavailable)
SECTIONS = {'collection', 'promotion', 'publish_deploy', 'model_usage'}
SPLIT_KEYS = KEYS | SECTIONS
PRIVATE = {'policy_status', 'approved_url_count', 'publish_waiting', 'release_id',
           'release_source', 'output_fingerprint'}
POLICY_INVALID = 'promotion_policy_invalid'
PROMOTION = {'eligible': 'claims_eligible_total', 'candidates': 'fact_candidates_total',
             'new_candidates_if_promoted': 'new_candidates_if_promoted', 'facts': 'facts_total'}
POLICY_KEYS = {'policy_status', 'approved_url_count'}
PUBLISH_KEYS = {'last_auto_publish_result', 'last_auto_publish_at', 'last_successful_release_id',
                'release_source', 'site_output_changed'}
QUOTA = ('model_insufficient_balance', 'insufficient_balance', 'model_rate_limited', 'rate_limited')
QUOTA_PROVIDERS = ('deepseek', 'glm', 'codex')


def observe_policy(settings, day):
    try:
        policy, warning = automatic_policy(settings, today=day)
    except CollectError as error:
        if error.reason != POLICY_INVALID:
            raise
        return load_policy(), POLICY_INVALID, None
    return policy, warning.get('warning', 'ok'), len({item['source_url'] for item in policy['approvals']})


def policy_valid(section, absent):
    status, count = section['policy_status'], section['approved_url_count']
    if absent != int(status == POLICY_ABSENT):
        return False
    if status == POLICY_INVALID:
        return count is None
    return type(count) is int and count >= 0 and (status == 'ok' or (status == POLICY_ABSENT and count == 0))


def release_valid(source, rid):
    if source == 'last_uploaded':
        try:
            artifact_stamp(rid)
            return True
        except ValueError:
            return False
    return (source is None and rid is None) or (source == 'managed_release' and digest(rid))


def private_valid(row):
    fingerprint = row['output_fingerprint']
    return (policy_valid(row, row['promotion_policy_absent']) and type(row['publish_waiting']) is bool
            and release_valid(row['release_source'], row['release_id'])
            and (fingerprint is None or (row['release_id'] is not None and digest(fingerprint))))


def collection(row):
    return {'pages': row['pages_fetched'], 'claims_new': row['claims_new'],
            'unverified_total': row['unverified_total']}


def split_valid(row, day):
    collected, promotion = row['collection'], row['promotion']
    publish, usage = row['publish_deploy'], row['model_usage']
    if (not all(isinstance(item, dict) for item in (collected, promotion, publish, usage))
            or collected != collection(row) or not counts_valid(collected, collected)
            or promotion.keys() != PROMOTION.keys() | POLICY_KEYS or publish.keys() != PUBLISH_KEYS
            or usage.keys() != {'deepseek_calls', 'quota_stops'} or not counts_valid(usage, usage)
            or usage['deepseek_calls'] != row['provider_calls']['deepseek']
            or usage['quota_stops'] > sum(row['provider_calls'].get(p, 0) for p in QUOTA_PROVIDERS)):
        return False
    observed = any(value is not None for value in promotion.values())
    if observed and (not counts_valid(promotion, PROMOTION)
                     or any(promotion[k] != row[v] for k, v in PROMOTION.items())
                     or not policy_valid(promotion, row['promotion_policy_absent'])):
        return False
    rid, changed = publish['last_successful_release_id'], publish['site_output_changed']
    if (not release_valid(publish['release_source'], rid) or (not observed and rid is not None)
            or (changed is not None and (type(changed) is not bool or rid is None))):
        return False
    result, stamp = publish['last_auto_publish_result'], publish['last_auto_publish_at']
    if result is None:
        return stamp is None
    try:
        event = kst_timestamp(stamp)
    except ValueError:
        return False
    return (result in ('pending', 'deployed', 'failed', 'no_change')
            and event.isoformat() == stamp and event < cutoff(day)
            and (result != 'pending' or (observed and event.date() == day)))


def output_digest(pairs):
    files = sorted(pairs)
    if not any(name == 'index.html' for name, _ in files):
        raise ValueError
    return hashlib.sha256(json_bytes(files)).hexdigest()


def static_files(root):
    # Only hash public build file types. Never follow links or silently skip
    # an unreadable directory, which would turn a partial tree into a baseline.
    suffixes = {'.html', '.css', '.js', '.svg', '.png', '.webp', '.jpg', '.jpeg', '.ico',
                '.woff2', '.otf', '.txt', '.xml', '.ics', '.json'}

    def walk(folder):
        for path in folder.iterdir():
            if (path.is_symlink() or path.name.startswith('.') or '\\' in path.name
                    or re.search(r'(?i)(auth|credential|secret|token|password|private.key|\.env)', path.name)):
                raise ValueError
            if path.is_dir():
                yield from walk(path)
            elif (path.is_file() and path.stat().st_nlink == 1
                  and (path.suffix.lower() in suffixes or path.name in ('_headers', '_redirects'))):
                yield path.relative_to(root).as_posix(), hashlib.sha256(read(path)).hexdigest()
            else:
                raise ValueError
    return walk(root)


def release_observation(root, baseline, manifest):
    try:
        pointer = uploaded_static(root)
    except (OSError, ValueError):
        if baseline is None:
            return None, None, None
        return baseline, 'managed_release', output_digest(
            (name, item['sha256']) for name, item in manifest['artifacts'].items())
    try:
        fingerprint = output_digest(static_files(pointer))
    except (*SOURCE_ERRORS, RecursionError):
        fingerprint = None
    return pointer.parent.name, 'last_uploaded', fingerprint


def log_outcomes(path, stop):
    try:
        if path.parent.is_symlink():
            return
        lines = read(path).splitlines()
    except (OSError, ValueError):
        return
    for line in lines:
        match = re.fullmatch(rb'(\S+) gate=([a-z0-9_]+) reason=([a-z0-9_]+)( operation=publish)?', line)
        if not match:
            continue
        stamp, gate, reason, failure = match.groups()
        if failure:
            result = 'failed'
        elif gate == b'publish' and reason in (b'deployed', b'no_change'):
            result = reason.decode()
        else:
            continue
        try:
            event = timestamp(stamp.decode('ascii'))
            if event is not None and event < stop:
                yield event.astimezone(KST), result
        except (ValueError, OverflowError):
            continue


class TavilyCutoffUnknown(ValueError):
    pass


def cutoff(day):
    return datetime.combine(day, CLOSE, KST)


@contextmanager
def ledger(path):
    try:
        path.stat()
    except FileNotFoundError:
        yield None
        return
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.25)
    try:
        deadline = monotonic() + 3
        db.set_progress_handler(lambda: monotonic() >= deadline, 1000)
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        yield db
    finally:
        db.close()


def has_table(db, table):
    return db is not None and db.execute(
        'SELECT 1 FROM sqlite_master WHERE type=? AND name=?', ('table', table)).fetchone() is not None


def request_log_has(db, column):
    return has_table(db, 'request_log') and any(
        row['name'] == column for row in db.execute('PRAGMA table_info(request_log)'))


def fetched_pages(db, bounds):
    if request_log_has(db, 'transfer_complete'):
        return db.execute('''SELECT count(*) FROM request_log WHERE ts>=? AND ts<?
            AND kind='body' AND status BETWEEN 200 AND 299 AND bytes>0 AND transfer_complete=1''', bounds).fetchone()[0]
    return 0


def frozen_seed_total(db, table):
    if not has_table(db, table) or not has_table(db, 'run_checkpoints'):
        return 0
    return db.execute(f'''SELECT count(*) FROM {table} WHERE seed_id=(
        SELECT cursor FROM run_checkpoints WHERE checkpoint_id='seed_freeze')''').fetchone()[0]


def counts_valid(row, keys):
    return all(type(row[key]) is int and row[key] >= 0 for key in keys)


def field_valid(counts):
    if (not isinstance(counts, dict) or counts.keys() != FIELD_COUNTS | FIELD_REASONS.keys()
            or not counts_valid(counts, FIELD_COUNTS)):
        return False
    for key, allowed in FIELD_REASONS.items():
        reasons = counts[key]
        if not isinstance(reasons, dict) or not reasons.keys() <= allowed or not counts_valid(reasons, reasons):
            return False
    return (counts['claims_eligible'] <= counts['claims_assessed']
            and counts['independent_pairs'] + counts['pairs_rejected'] == counts['pairs_assessed']
            and sum(counts['value_group_rejections'].values()) == counts['value_groups_without_candidate']
            <= counts['value_groups_assessed'])


def metrics_valid(row, keys):
    if not counts_valid(row, keys - {'promotion_by_field', 'reconfirm_failed_by_reason'}):
        return False
    if keys & RECONFIRM_KEYS:
        failures = row.get('reconfirm_failed_by_reason')
        if (not RECONFIRM_KEYS <= keys or not isinstance(failures, dict)
                or not failures.keys() <= RECONFIRM_FAILURES or not counts_valid(failures, failures)
                or row['reconfirm_attempted'] != row['reconfirm_confirmed'] + row['reconfirm_mismatch']
                + sum(failures.values())):
            return False
    if 'promotion_by_field' not in keys:
        return True
    fields = row['promotion_by_field']
    return (row['promotion_policy_absent'] in (0, 1)
            and isinstance(fields, dict) and fields.keys() == DIAGNOSTIC_FIELDS
            and all(field_valid(counts) for counts in fields.values())
            and all(row[key + '_total'] == sum(counts[key] for counts in fields.values())
                    for key in ('claims_assessed', 'claims_eligible')))


class DailyMetrics:
    def __init__(self, root, settings, clock, *, testing=False):
        self.root = root
        self.directory = root / 'metrics'
        self.settings = settings
        self.clock = clock
        self.testing = testing
        self.outbox = Outbox(root)
        self.output = self.directory / 'collect-daily.jsonl'
        self.journal = self.directory / 'append.json'
        self.initialized = self.directory / 'initialized.json'
        self.observations = self.directory / 'observations'
        self.guard = self.directory / 'daily.lock'
        self.active_path = settings.active_dir / 'active.sqlite3'
        self.claim_path = settings.data_dir / 'collector.sqlite3'
        self.model_path = settings.active_dir / 'collect-runtime.sqlite3'

    def run(self):
        try:
            with lock(self.guard):
                self._run()
        except Busy:
            pass
        except SOURCE_ERRORS:
            print('metrics_state_unreadable', file=sys.stderr)

    def _run(self):
        now = kst_now(self.clock)
        today = now.date()
        try:
            first = date.fromisoformat(read_json(self.initialized)['date'])
        except FileNotFoundError:
            if now >= cutoff(today):
                return
            first = today
            replace(self.initialized, json_bytes({'date': first.isoformat()}))

        self._recover_append()
        try:
            current = read(self.output)
        except FileNotFoundError:
            current = b''
        if current and not current.endswith(b'\n'):
            raise ValueError('metrics_output_invalid')
        closed = set()
        for line in current.splitlines():
            row = json.loads(line)
            if not self._valid_line(row) or row['date'] in closed:
                raise ValueError('metrics_output_invalid')
            closed.add(row['date'])

        offset, prefix = len(current), hashlib.sha256(current)
        day = first
        while cutoff(day) <= now:
            if day.isoformat() not in closed:
                try:
                    data = json_bytes(self._report(day, first))
                except TavilyCutoffUnknown:
                    print(f'metrics_tavily_cutoff_unknown {day.isoformat()}', file=sys.stderr)
                except SOURCE_ERRORS:
                    print(f'metrics_date_unavailable {day.isoformat()}', file=sys.stderr)
                else:
                    replace(self.journal, json_bytes({'offset': offset, 'line': data.decode(),
                                                      'prefix_sha256': prefix.hexdigest()}))
                    self._recover_append()
                    offset += len(data)
                    prefix.update(data)
            day += timedelta(days=1)

        if kst_now(self.clock) < cutoff(today):
            try:
                self._capture(today)
            except SOURCE_ERRORS:
                # Record a failed observation only if a valid observation never landed.
                path = self._path(today)
                if not path.exists():
                    replace(path, json_bytes({'unavailable': True}))
                print(f'metrics_observation_unavailable {today.isoformat()}', file=sys.stderr)

    def _path(self, day):
        return self.observations / f'{day.isoformat()}.json'

    def _tavily(self, day):
        days = read_tavily(self.settings.data_dir / 'tavily_usage.json')['budgets']['tavily']['days']
        return days.get(day.isoformat(), {}).get('used', 0)

    def _capture(self, day):
        now = kst_now(self.clock)
        with ExitStack() as stack:
            claims = connect_readonly(self.settings.data_dir)
            if claims is not None:
                stack.enter_context(closing(claims))
            # Include historical claims that read_claims filters out.
            has_evidence = any(has_table(claims, table) and
                               claims.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() is not None
                               for table in ('claims', 'fact_candidates'))
            assembled = current_inventory(self.settings, now=now, testing=self.testing,
                                          bounded=True, allow_missing=not has_evidence)
            inputs = {}
            if assembled['db_status'] == 'ok':
                inputs = snapshot_assessment_inputs(claims, assembled, clock=self.clock, testing=self.testing)
            observed = read_claims(claims)
            existing = stored_candidates(claims)
        policy, status, approved = observe_policy(self.settings, day)
        assessment = assess(observed, existing, policy, now=now, include_diagnostics=True, **inputs)
        facts = assessment['facts']
        persisted = {row['candidate_id'] for row in existing}
        with ledger(self.active_path) as active:
            seeds = (active.execute('SELECT count(DISTINCT id) FROM seed_candidates').fetchone()[0]
                     if has_table(active, 'seed_candidates') else 0)
            seed_domains = frozen_seed_total(active, 'seed_domains')
            seed_venues = frozen_seed_total(active, 'seed_venues')
        supporting = {cid for row in facts for cid in row['supporting_claim_ids']}
        unverified = {item['claim_id'] for item in observed if item['status'] == 'source_claim'} - supporting
        tavily = self._tavily(day)
        rm = release_module()
        # Pending records bind to managed digests, even when we report an upload timestamp.
        try:
            baseline, _, manifest = managed_release(self.outbox, rm)
        except (*SOURCE_ERRORS, rm.GateError, RecursionError):
            baseline = manifest = None
        rid, source, fingerprint = release_observation(self.root, baseline, manifest)
        pending = pending_state(self.outbox, baseline, rm)
        waiting = pending.get('phase') == 'waiting' and (baseline is None or pending['baseline_related'])
        taken_at = kst_now(self.clock)
        if taken_at.date() == day and taken_at < cutoff(day):
            replace(self._path(day), json_bytes({
                'report_schema': 'split_v1', 'policy_status': status, 'approved_url_count': approved,
                'publish_waiting': waiting, 'release_id': rid, 'release_source': source,
                'output_fingerprint': fingerprint,
                'observed_at': taken_at.isoformat(), 'seeds_total': seeds,
                'targets': len({identity(row) for row in assembled['authorization']}),
                'facts_total': len(facts), 'unverified_total': len(unverified), 'tavily_used': tavily,
                'seed_domains_total': seed_domains, 'seed_venues_total': seed_venues,
                'fact_candidates_total': len(existing),
                'promotion_policy_absent': int(status == POLICY_ABSENT),
                'promotion_by_field': assessment['by_field'],
                'claims_assessed_total': len(assessment['claims']),
                'claims_eligible_total': sum(row['promotion_eligible'] for row in assessment['claims']),
                'new_candidates_if_promoted': sum(row['candidate_id'] not in persisted
                                                  for row in assessment['fact_candidates']),
            }))

    def _observation(self, day, first):
        for offset in range((day - first).days + 1):
            observed_day = day - timedelta(days=offset)
            try:
                row = read_json(self._path(observed_day))
                taken_at = kst_timestamp(row['observed_at'])
                keys = row.keys() - {'observed_at'}
                if 'report_schema' in keys:
                    if row['report_schema'] == 'split_v1':
                        if keys != INVENTORY | PRIVATE | {'report_schema'} or not private_valid(row):
                            raise ValueError('observation_invalid')
                        keys -= PRIVATE
                    elif row['report_schema'] != 'reconfirm' or keys != INVENTORY | {'report_schema'}:
                        raise ValueError('observation_invalid')
                    keys.remove('report_schema')
                if (taken_at.date() != observed_day or taken_at >= cutoff(observed_day)
                        or keys not in (LEGACY_INVENTORY, PRE_PROMOTION_INVENTORY, INVENTORY)
                        or not metrics_valid(row, keys)):
                    raise ValueError('observation_invalid')
            except FileNotFoundError:
                continue
            except SOURCE_ERRORS:
                if offset:
                    continue
                raise
            if offset and self._tavily(day):
                raise TavilyCutoffUnknown
            del row['observed_at']
            if offset:
                row['tavily_used'] = 0
            return taken_at, row
        raise ValueError('observation_missing')

    def _publish_deploy(self, day, taken_at, state):
        stop = cutoff(day)
        latest = None
        if state.get('publish_waiting'):
            latest = (taken_at, 'pending')
        # A log beats waiting on ties, and a bound receipt beats either.
        for event in log_outcomes(self.root / 'publish' / 'publish.log', stop):
            if latest is None or event[0] >= latest[0]:
                latest = event
        receipt = self.outbox.latest_outcome(stop)
        if receipt and (latest is None or receipt[0] >= latest[0]):
            latest = receipt
        changed = None
        if state.get('output_fingerprint'):
            previous = day - timedelta(days=1)
            try:
                _, prior = self._observation(previous, previous)
            except SOURCE_ERRORS:
                pass
            else:
                if prior.get('output_fingerprint'):
                    changed = prior['output_fingerprint'] != state['output_fingerprint']
        return {'last_auto_publish_result': latest[1] if latest else None,
                'last_auto_publish_at': latest[0].isoformat() if latest else None,
                'last_successful_release_id': state.get('release_id'),
                'release_source': state.get('release_source'), 'site_output_changed': changed}

    def _report(self, day, first):
        taken_at, observed = self._observation(day, first)
        schema = observed.pop('report_schema', None)
        state = {key: observed.pop(key) for key in PRIVATE if key in observed}
        start, stop = datetime.combine(day, time(), KST), cutoff(day)
        bounds = (start.isoformat(), stop.isoformat())
        seeds_new = pages = claims_new = 0
        with ledger(self.active_path) as active:
            if has_table(active, 'seed_candidates'):
                seeds_new = active.execute('''SELECT count(DISTINCT id) FROM seed_candidates
                     WHERE first_seen>=? AND first_seen<?''', bounds).fetchone()[0]
            pages = fetched_pages(active, bounds)
            if 'fact_candidates_total' in observed:
                observed['seed_tavily_calls'] = (active.execute("""SELECT count(*) FROM request_log
                    WHERE ts>=? AND ts<? AND kind='api' AND adapter='seeds:tavily'""", bounds).fetchone()[0]
                    if request_log_has(active, 'adapter') else 0)
        # Each Fetcher has one audit destination. Policy timing in the fallback
        # ledger has its own tables and contributes no duplicate request rows.
        with ledger(self.settings.active_dir / AUDIT_FILE) as fallback:
            pages += fetched_pages(fallback, bounds)
        with ledger(self.claim_path) as claims:
            if schema in ('reconfirm', 'split_v1'):
                observed.update(reconfirm_counts(claims, bounds=bounds))
            if has_table(claims, 'claims'):
                claims_new = claims.execute('''SELECT count(DISTINCT c.claim_id)
                    FROM claims c JOIN receipts r USING(receipt_id)
                    WHERE r.created_at>=? AND r.created_at<?''', bounds).fetchone()[0]
        provider_calls = dict.fromkeys(PRE_GLM_PROVIDERS, 0)
        quota_stops = 0
        with ledger(self.model_path) as model:
            if has_table(model, 'model_usage'):
                placeholders = ','.join('?' for _ in PROVIDERS)
                for provider, calls, stops in model.execute(f"""
                        SELECT provider,count(*),count(CASE WHEN outcome IN (?,?,?,?) THEN 1 END)
                        FROM model_usage WHERE dispatched_at>=? AND dispatched_at<?
                        AND provider IN ({placeholders}) GROUP BY provider""", (*QUOTA, *bounds, *PROVIDERS)):
                    provider_calls[provider] = calls
                    if provider in QUOTA_PROVIDERS:
                        quota_stops += stops
        outcomes = self.outbox.terminal_attempts(start, stop)
        report = {**observed, 'date': day.isoformat(), 'seeds_new': seeds_new, 'pages_fetched': pages,
                  'claims_new': claims_new, 'deploys': outcomes.count('deployed'),
                  'deploy_failures': outcomes.count('failed'), 'provider_calls': provider_calls}
        if schema == 'split_v1':
            if taken_at.date() == day:
                promotion = {k: observed[v] for k, v in PROMOTION.items()}
                promotion.update({k: state[k] for k in POLICY_KEYS})
            else:
                state = {}
                promotion = dict.fromkeys(PROMOTION.keys() | POLICY_KEYS)
            report.update(collection=collection(report), promotion=promotion,
                          publish_deploy=self._publish_deploy(day, taken_at, state),
                          model_usage={'deepseek_calls': provider_calls['deepseek'], 'quota_stops': quota_stops})
        return report

    @staticmethod
    def _valid_line(row):
        if not isinstance(row, dict) or row.keys() not in (
                LEGACY_KEYS, PRE_PROMOTION_KEYS, PRE_RECONFIRM_KEYS, KEYS, SPLIT_KEYS):
            return False
        try:
            day = date.fromisoformat(row['date'])
        except (ValueError, TypeError):
            return False
        return (day.isoformat() == row['date'] and isinstance(row['provider_calls'], dict)
                and set(row['provider_calls']) in (set(PROVIDERS), set(PRE_GLM_PROVIDERS), set(LEGACY_PROVIDERS))
                and counts_valid(row['provider_calls'], row['provider_calls'])
                and metrics_valid(row, row.keys() - {'date', 'provider_calls'} - SECTIONS)
                and (row.keys() != SPLIT_KEYS or split_valid(row, day)))

    def _recover_append(self):
        try:
            pending = read_json(self.journal)
        except FileNotFoundError:
            return
        offset, data = pending['offset'], pending['line'].encode()
        if (type(offset) is not int or offset < 0 or not data.endswith(b'\n')
                or not self._valid_line(json.loads(data)) or json_bytes(json.loads(data)) != data):
            raise ValueError('metrics_journal_invalid')
        fd = os.open(self.output, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'r+b') as stream:
            size = stream.seek(0, os.SEEK_END)
            if size < offset or size > offset + len(data):
                raise ValueError('metrics_append_conflict')
            stream.seek(0)
            before = stream.read(offset)
            if ((before and not before.endswith(b'\n'))
                    or hashlib.sha256(before).hexdigest() != pending['prefix_sha256']):
                raise ValueError('metrics_append_conflict')
            prefix = stream.read()
            if not data.startswith(prefix):
                raise ValueError('metrics_append_conflict')
            if len(prefix) < len(data):
                stream.write(data[len(prefix):])
                stream.flush()
            os.fsync(stream.fileno())
        sync_directory(self.directory)
        self.journal.unlink()
        sync_directory(self.directory)

