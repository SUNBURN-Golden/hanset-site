"""Web runs and desktop Instagram ingestion. No browser session is read or launched."""
import json
import logging
import re
import sqlite3
from collections import OrderedDict
from contextlib import ExitStack, closing
from pathlib import Path
from urllib.parse import urlsplit

from hanset_active.config import Settings
from hanset_active.db import connect as active_connect, deterministic_id
from hanset_active import web_proxy
from hanset_active.fetcher import Fetcher
from hanset_active.host_policy import BACKOFF_STATUSES
from hanset_active.locks import AlreadyRunning as ActiveBusy
from hanset_active.locks import RunLock
from hanset_active.network_store import open_audit, open_leases
from hanset_active.util.pii import strip_pii
from hanset_active.util.timeutil import Clock, kst_now
from hanset_active.util.urls import registrable_domain
from hanset_twin.daemon import AlreadyRunning as CollectorBusy
from hanset_twin.daemon import ProcessLock

from . import CollectError, codex_exec, published_priority, reconfirm, runtime, store
from .config import IG_READ_MAX, SUBPAGE_MAX, CollectSettings, domain_allowed
from .deepseek import DeepSeek, Policy, credentials_present
from .ground import SUMMARY_INSTRUCTION, parse_items, secrets, summary_items
from .ingest import load_watchlist, parse_batch, security_flag, within_window
from .state import State
from .store import connect as claim_connect
from .store import (digest, record, prune_web_target_blocks, recent_web_target_block,
                    remember_web_target_block, remember_web_target_observation, reopen_non_news_robots_holds,
                    validated_authorization, web_target_history)
from .targets import LINK_IDENTITY, canonical_requested_url, eligible_jobs, fetch_url_allowed, resolve_jobs, search_specs
from .web import classify_page, select_subpages
from .web_extraction import WebExtraction, batches_fit, page_text
from .web_grants import WebGrants
from ..crawl_policy import COLLECTION
from .plan import assemble_targets, ensure_daily_plan, identity, load_targets, local_target_order, order_targets
from .promotion_ops import POLICY_ABSENT, automatic_policy, current_inventory, snapshot_assessment_inputs
from .watchlist_proposals import inspect_page, write_proposals

RETRYABLE = frozenset({
    'model_timeout', 'model_transport', 'model_rate_limited', 'model_invalid',
    'model_unavailable', 'model_auth', 'model_input_limit', 'missing_credentials',
    'model_insufficient_balance', 'model_interrupted', 'model_budget_exhausted',
    'model_provider_mismatch',
})
# Scheduled runs hold new long completions before the 25-minute supervisor
# deadline. Manual runs (facts_only=False) never set a deadline.
COLLECT_TIMEOUT_SECONDS = 25 * 60
DEADLINE_MARGIN = 90
PAGE_SAMPLE = 200
PROMOTION_DIAGNOSTICS = (
    POLICY_ABSENT, 'promotion_policy_invalid', 'promotion_adhoc_targets',
    'promotion_authorization_unavailable', 'promotion_write_failed',
)


def _base(state_name, reason, *, success, collected, mode, pages=None, rejections=None):
    body = {
        'state': state_name,
        'reason': reason,
        'success': success,
        'collected': collected,
        'mode': mode,
        'pages': pages or [],
    }
    if mode == 'web':
        body['proxy_heal'] = web_proxy.new_heal_status()
    if rejections:
        body['rejections'] = rejections
    return body


def public_result(result):
    pages = []
    for page in (result.get('pages') or [])[:PAGE_SAMPLE]:
        if not isinstance(page, dict):
            continue
        url = page.get('url') if isinstance(page.get('url'), str) else ''
        disposition = page.get('disposition') if isinstance(page.get('disposition'), str) else 'error'
        if len(disposition) > 80 or not disposition.replace('_', '').isalnum():
            disposition = 'error'
        pages.append({'url': strip_pii(url)[:500], 'disposition': disposition})
    out = {
        'state': result.get('state') if isinstance(result.get('state'), str) else 'error',
        'reason': result.get('reason') if isinstance(result.get('reason'), str) else 'runtime_error',
        'success': bool(result.get('success')),
        'collected': bool(result.get('collected')),
        'mode': result.get('mode') if result.get('mode') in ('web', 'instagram', 'status') else 'web',
        'pages': pages,
        'counts': result.get('counts') if isinstance(result.get('counts'), dict) else {},
        'budgets': result.get('budgets') if isinstance(result.get('budgets'), dict) else {},
    }
    if isinstance(result.get('at'), str):
        out['at'] = result['at']
    rejections = result.get('rejections')
    if isinstance(rejections, dict) and all(
            isinstance(key, str) and key.replace('_', '').isalnum() and type(value) is int and 0 <= value
            for key, value in rejections.items()):
        out['rejections'] = dict(rejections)
    summary = result.get('reconfirm')
    if isinstance(summary, dict):
        from .daily_metrics import RECONFIRM_KEYS, metrics_valid
        if (RECONFIRM_KEYS <= summary.keys() and metrics_valid(summary, RECONFIRM_KEYS)
                and isinstance(summary.get('stop'), str) and summary['stop'] in reconfirm.STOPS):
            out['reconfirm'] = {key: summary[key] for key in (*RECONFIRM_KEYS, 'stop')}
            for key in reconfirm.PROGRESS:
                if type(summary.get(key)) is int and summary[key] >= 0:
                    out['reconfirm'][key] = summary[key]
            if summary.get('mapping_unavailable') is True:
                out['reconfirm']['mapping_unavailable'] = True
            if summary.get('reconfirm_starved') is True:
                out['reconfirm']['reconfirm_starved'] = True
                if summary.get('reconfirm_starved_reason') == reconfirm.STARVED_REASON:
                    out['reconfirm']['reconfirm_starved_reason'] = reconfirm.STARVED_REASON
            attribution = summary.get('cohort_attribution')
            if (isinstance(attribution, dict) and set(attribution) <= reconfirm.ATTRIBUTION_BUCKETS
                    and all(type(value) is int and value >= 0 for value in attribution.values())):
                out['reconfirm']['cohort_attribution'] = dict(attribution)
            cohort_failed = summary.get('cohort_failed_by_reason')
            if (isinstance(cohort_failed, dict) and set(cohort_failed) <= store.RECONFIRM_FAILURES
                    and all(type(value) is int and value >= 0 for value in cohort_failed.values())):
                out['reconfirm']['cohort_failed_by_reason'] = dict(cohort_failed)
    providers = result.get('provider')
    if isinstance(providers, dict) and all(
            key in runtime.PROVIDERS and type(value) is int and 0 <= value
            for key, value in providers.items()):
        out['provider'] = dict(providers)
    if result.get('deepseek_skipped') == 'insufficient_balance':
        out['deepseek_skipped'] = 'insufficient_balance'
    if result.get('qwen_skipped') == 'insufficient_balance':
        out['qwen_skipped'] = 'insufficient_balance'
    if result.get('provider_mismatch') is True:
        out['provider_mismatch'] = True
    promotion = result.get('promotion')
    if isinstance(promotion, dict):
        reason, changed = promotion.get('reason'), promotion.get('changed_candidates')
        if reason in PROMOTION_DIAGNOSTICS:
            out['promotion'] = {'reason': reason}
        elif reason == 'ok' and type(changed) is int and changed >= 0:
            out['promotion'] = {'reason': 'ok', 'changed_candidates': changed}
        if 'promotion' in out and promotion.get('warning') == POLICY_ABSENT:
            out['promotion']['warning'] = POLICY_ABSENT
    heal = result.get('proxy_heal')
    if (isinstance(heal, dict) and
            set(heal) == {'attempted', 'heal_exit', 'retries', 'recovered'} and
            type(heal['attempted']) is bool and type(heal['recovered']) is bool and
            (heal['heal_exit'] is None or type(heal['heal_exit']) is int) and
            type(heal['retries']) is int and 0 <= heal['retries'] <= 3):
        out['proxy_heal'] = {key: heal[key] for key in (
            'attempted', 'heal_exit', 'retries', 'recovered')}
    egress = result.get('web_egress')
    if (out['mode'] in ('web', 'status') and isinstance(egress, dict)
            and set(egress) == {'event', 'mode', 'reason', 'phase'}
            and egress['event'] == web_proxy.FALLBACK_EVENT and egress['mode'] == 'direct'
            and egress['reason'] in web_proxy.FALLBACK_REASONS
            and egress['phase'] in web_proxy.FALLBACK_PHASES):
        out['web_egress'] = dict(egress)
    timings = result.get('timings')
    if (isinstance(timings, dict)
            and all(isinstance(key, str) and key.replace('_', '').isalnum()
                    and type(value) is int and 0 <= value for key, value in timings.items())):
        out['timings'] = dict(timings)
    blob = json.dumps(out, ensure_ascii=False)
    for secret in secrets():
        blob = blob.replace(secret, '[redacted]')
    return json.loads(blob)


def _finish(state, body, clock):
    body['at'] = kst_now(clock).isoformat()
    body['counts'] = {**state.data['counts'], **body.get('counts', {})}
    body['budgets'] = dict(state.data['budgets'])
    body['provider'] = dict(state.model_providers)
    if state.deepseek_skipped == 'insufficient_balance':
        body['deepseek_skipped'] = 'insufficient_balance'
    if state.qwen_skipped == 'insufficient_balance':
        body['qwen_skipped'] = 'insufficient_balance'
    if state.provider_mismatch:
        body['provider_mismatch'] = True
    if state.proxy_heal is not None:
        body['proxy_heal'] = dict(state.proxy_heal)
    clean = public_result(body)
    state.write_status(clean)
    return clean


def _prepare_dir(path):
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)


def _extract_summaries(rows, *, settings, state, session, qwen_session, clock):
    pages, claims = [], 0
    with (closing(claim_connect(settings.data_dir)) as db,
          DeepSeek(state, model=settings.model, session=session, qwen_session=qwen_session) as router):

        def commit(batch):
            if not batch:
                return
            parsed = router.ask(summary_items(batch), policy=Policy.EXTRACTION,
                                instruction=SUMMARY_INSTRUCTION,
                                validate=lambda answer: parse_items(answer, batch))
            for row, (grounded, _) in zip(batch, parsed):
                disposition, ids = record(
                    db, kind='instagram', url=row['url'], text_hash=digest(row['text']), disposition='applied',
                    claims=grounded, venue_id=row['venue_id'], venue_key=row['venue_key'],
                    seen_at=row['seen_at'], clock=clock)
                seen(row, disposition, len(ids))

        def seen(row, disposition, added=0):
            nonlocal claims
            state.data['counts']['ig_reads'] += 1
            state.data['counts']['claims'] += added
            state.complete(row['url'], disposition)
            claims += added
            pages.append({'url': row['url'], 'disposition': disposition})

        batch = []
        for row in rows:
            if db.execute(
                "SELECT 1 FROM receipts WHERE source_kind='instagram' AND source_url=? AND content_hash=?",
                (row['url'], digest(row['text']))).fetchone():
                seen(row, 'duplicate')
                continue
            if not batches_fit(summary_items(batch + [row]), SUMMARY_INSTRUCTION):
                commit(batch)
                batch = []
            batch.append(row)
        commit(batch)
    return pages, claims


def _default_search(host_dir, router=None):
    from hanset_active.search import SearchOutcome, discover_known_venue
    from hanset_active.discover.seeds import TavilyRun

    run = TavilyRun()

    def search(*args, **kwargs):
        if router and router.dispatch_stop():
            return SearchOutcome('skipped', 'tavily_skipped')
        outcome = discover_known_venue(*args, dispatch_guard=run.search_allowed, host_dir=host_dir, public_source=True, **kwargs)
        if outcome.reason in ('tavily_provider_quota', 'tavily_access_blocked', 'tavily_rate_limited'):
            run.stop_on(outcome.reason)
        return outcome

    return search


def run_web(settings, *, targets_path=None, clock=None, session=None, qwen_session=None, search=None, testing=False,
            planner=None, planner_session=None, admission=None, collector_lock_held=False):
    clock = clock or Clock()
    started = clock.monotonic()
    mode = 'web'
    try:
        _prepare_dir(settings.data_dir)
        with ExitStack() as stack:
            if not collector_lock_held:
                stack.enter_context(ProcessLock(settings.data_dir / 'daemon.lock'))
            codex_exec.schedule_recovery(settings.active_dir)
            now = kst_now(clock)
            resolution = None
            if admission is not None and not targets_path:
                try:
                    resolution = automatic_policy(settings, today=now.date())
                except CollectError as error:
                    # Preserve ordinary collection and fail closed for reviewed priorities.
                    resolution = ({'approvals': []}, {'reason': error.reason})
            resolved = resolution[0] if resolution else None
            # Materialize authorization before opening a writable active DB.
            if targets_path is not None:
                assembled = dict(db_status='ok', directory_domains=(), recorded_venues=[])
            else:
                assembled = assemble_targets(settings, now=now, testing=testing, resolved=resolved)
            active = None
            if assembled['db_status'] == 'ok':
                try:
                    active = stack.enter_context(closing(active_connect(settings.active_dir / 'active.sqlite3', create=False)))
                    if targets_path is not None:
                        from ..discover.listings import snapshot
                        assembled['directory_domains'] = snapshot(active)
                        assembled['recorded_venues'] = [dict(v) for v in active.execute('SELECT * FROM venues')]
                except sqlite3.OperationalError:
                    # The database can disappear after the read-only snapshot.
                    assembled['db_status'] = 'unreadable'
                    if not targets_path:
                        assembled = assemble_targets(settings, now=now, testing=testing, resolved=resolved)
            assembled.update(resolved=resolved, assessment_at=now, started=started)
            audit = active if active is not None else stack.enter_context(closing(open_audit(settings.active_dir)))
            restored = set()
            adhoc = {'reason': 'adhoc_targets_local_order', 'processed': 0}
            recovery = adhoc if targets_path is not None else _change_cycle(settings, testing=testing, export=False,
                                     clock=clock, resolved=resolved, now=now, restored=restored)
            assembled['restored'] = restored
            try:
                result = _run_web(settings, targets_path=targets_path, clock=clock, session=session, search=search,
                                  testing=testing, planner=planner, planner_session=planner_session,
                                  qwen_session=qwen_session, active=active, audit=audit, assembled=assembled,
                                  facts_only=admission is not None)
            finally:
                changes = adhoc if targets_path is not None else _change_cycle(settings, testing=testing, clock=clock,
                                        resolved=resolved, now=now)
            result['changes'] = changes
            if targets_path is None and recovery.get('reason') not in ('ok', 'no_events'):
                result['changes']['recovery_reason'] = recovery['reason']
            promote_start = clock.monotonic()
            result['promotion'] = {'reason': 'promotion_adhoc_targets'} if targets_path is not None else _promote_after_web(settings, clock, targets_path=None, testing=testing,
                                                      resolution=resolution, now=now if resolution else None)
            result.setdefault('timings', {})['promotion'] = max(0, int(clock.monotonic() - promote_start))
            # Persist only fixed side diagnostics, never exception strings.
            status = settings.data_dir / 'status.json'
            if status.exists():
                from .state import atomic_json
                try:
                    atomic_json(status, result)
                except (CollectError, OSError):
                    pass  # Side-artifact status must not invalidate collection.
            return result
    except CollectorBusy:
        return public_result(_base('already_running', 'already_running', success=False, collected=False, mode=mode))
    except CollectError as error:
        return public_result(_base('error', error.reason, success=False, collected=False, mode=mode))
    except (OSError, sqlite3.Error):
        return public_result(_base('error', 'state_corrupt', success=False, collected=False, mode=mode))


def _rotate_seed_jobs(pending, last_fetched):
    """Use seed history within the normal queue while retaining plan ties."""
    if not any(job['seed_url'] for job in pending.values()):
        return pending
    fresh, fresh_seeds, revisits = [], [], []
    for url, job in pending.items():
        item = (url, job)
        if digest(url) in last_fetched:
            revisits.append(item)
        else:
            (fresh_seeds if job['seed_url'] else fresh).append(item)
    # Keep nonseed revisit positions and fill seed positions oldest first.
    seed_revisits = iter(sorted((item for item in revisits if item[1]['seed_url']),
                                key=lambda item: last_fetched[digest(item[0])]))
    return OrderedDict(fresh + fresh_seeds + [next(seed_revisits) if job['seed_url'] else (url, job)
                                             for url, job in revisits])


def _run_web(settings, *, targets_path, clock, session, search, testing, planner=None,
             planner_session=None, qwen_session=None, active, audit, assembled, facts_only=False):
    state = State(settings.data_dir, clock, active_dir=settings.active_dir)
    deadline = None
    if facts_only:
        # Only scheduled payloads hold new long completions near the 25-minute
        # supervisor deadline; manual runs keep the current unlimited behavior.
        deadline = assembled['started'] + COLLECT_TIMEOUT_SECONDS - DEADLINE_MARGIN
    with (closing(runtime.connect(settings.active_dir)) as ledger,
          DeepSeek(state, model=settings.model, session=session, started=assembled['started'],
                   qwen_session=qwen_session, deadline=deadline) as router):
        return _drain_web(settings, state, ledger, router, targets_path=targets_path, clock=clock,
                          search=search, testing=testing, planner=planner, planner_session=planner_session, active=active,
                          audit=audit, assembled=assembled, facts_only=facts_only)


def _drain_web(settings, state, ledger, router, *, targets_path, clock, search, testing, planner, planner_session, active, audit, assembled, facts_only):
    router.scheduled = facts_only
    gaps = {} if targets_path else assembled['published_gaps']
    state.proxy_heal = web_proxy.new_heal_status()
    timings = {}
    path = Path(targets_path) if targets_path else settings.data_dir / 'web_targets.json'
    if targets_path:
        from .config import outside
        path = outside(path)
    if targets_path:
        disabled = []
        targets, targets_status = load_targets(path, testing=testing, disabled=disabled)
        from .targets import restrict_targets
        complete = active is not None and targets_status in ('ok', 'empty')
        targets = restrict_targets(targets, assembled['directory_domains'], complete=complete,
                                   recorded=assembled['recorded_venues'])
        # Ad-hoc input never reads/writes the daily plan or invokes its model.
        targets = local_target_order(settings, targets, now=kst_now(clock))
        planning_notes = [{'code': 'adhoc_targets_local_order', 'count': 1}]
    else:
        targets, targets_status = assembled['targets'], assembled['targets_status']
        disabled = assembled['disabled']
        complete = active is not None and targets_status != 'invalid'
        plan_start = clock.monotonic()
        plan = ensure_daily_plan(settings, state, targets, targets_status, clock=clock,
                                 planner=planner, planner_session=planner_session, testing=testing,
                                 assembled=assembled, router=router)
        timings['plan'] = max(0, int(clock.monotonic() - plan_start))
        targets, planning_notes = order_targets(
            local_target_order(settings, assembled['authorization'], now=kst_now(clock), materialized=assembled['snapshot']), plan)
    if targets_status == 'invalid':
        return _finish(state, _base('error', 'targets_invalid', success=False, collected=False, mode='web'), clock)
    active_settings = Settings(
        data_dir=settings.active_dir,
        testing=testing,
        allow_private_hosts=testing,
    )
    history = None
    skipped = {}
    deferred_urls = set()
    unsafe = 0
    egress = None
    egress_resolved = False
    extraction = None
    reopened = {}
    summary = None
    fetcher = None
    blocked = None
    fetched_pages = {}
    answers = {}
    approved, due, offered, deferred_approved = set(), set(), set(), set()
    progress = {}
    cohort = set()

    def evidence_row(key, job, page):
        auth = page['source_authorization']
        return {**job, 'requested_url': key, 'source_authorization': auth,
                'source_type': 'own_site' if auth else 'third_party', 'text': page['text'],
                'seen_at': page['seen_at'], 'final_url': page['final_url'], '_testing': testing,
                '_facts_only': facts_only, '_refresh': (key, *identity(job)) in due}

    def extract_approved():
        for key, (job, page) in fetched_pages.items():
            if (key not in offered and (key, *identity(job)) in approved
                    and page['disposition'] == 'ready'):
                if not extraction.offer(evidence_row(key, job, page)):
                    deferred_approved.add(key)
                offered.add(key)
        extraction.flush()

    def sample(url, disposition):
        if len(pages) < PAGE_SAMPLE:
            pages.append({'url': url, 'disposition': disposition})

    def finish_web(body):
        # Fetch/extraction results take precedence over cooldown notes in the
        # bounded public page list; the aggregate retains the full skip count.
        if summary is not None:
            selected_ids = summary.pop('_selected_ids', ())
            accounting = store.reconfirm_cohort(history, cohort, summary.get('run_id'), end_now=kst_now(clock),
                                                selected_ids=selected_ids)
            summary.update(progress, cohort_size=len(cohort),
                           bindings_restored=len(grants.restored | assembled.get('restored', set())), bindings_rejected=len(grants.rejected),
                           approved_refreshed=extraction.counts.get('approved_refreshed', 0))
            summary.update(accounting)
            summary['incoming_unconfirmed'] = accounting['cohort_incoming']
            # A violated invariant drops only the cohort accounting, never the
            # rest of the reconfirm summary, and never the run itself. The
            # pre-existing cohort_size/cohort_remaining/cohort_confirmed/
            # incoming_unconfirmed fields are restored from the legacy scan so
            # no partial, internally inconsistent cohort view is published.
            if not reconfirm.cohort_valid(summary):
                for key in accounting:
                    summary.pop(key, None)
                remaining, incoming, confirmed = 0, 0, 0
                for claim in store.read_claims(history, include_superseded=True):
                    if claim['extraction_method'] != 'rules':
                        continue
                    if claim['claim_id'] in cohort:
                        confirmed += int(claim['model_confirmed'])
                        remaining += int(not claim['model_confirmed'] and not claim['superseded'])
                    elif not claim['model_confirmed'] and not claim['superseded']:
                        incoming += 1
                summary.update(cohort_remaining=remaining, cohort_confirmed=confirmed,
                               incoming_unconfirmed=incoming)
            summary.pop('run_id', None)
            if router.quota:
                summary['stop'] = 'quota'
            body['reconfirm'] = summary
        body['pages'].extend({'url': url, 'disposition': 'recent_block_skipped'} for url in skipped)
        rejections = {**(body.get('rejections') or {}), **{k: v for k, v in reopened.items() if v}}
        if extraction is not None:
            body['counts'] = extraction.counts
            rejections.update(extraction.rejections)
        if skipped:
            rejections['recent_block_skipped'] = len(skipped)
        if unsafe:
            rejections['unsafe_url_skipped'] = unsafe
        if deferred_urls:
            rejections['recent_unchanged_deferred'] = len(deferred_urls)
        if rejections:
            body['rejections'] = rejections
        if egress is not None and (fallback := egress.public()):
            body['web_egress'] = fallback
        if timings:
            body['timings'] = timings
        return _finish(state, body, clock)

    def cooling(url, identity_mode=None):
        if recent_web_target_block(history, url, clock=clock, testing=testing, identity_mode=identity_mode):
            skipped[url] = True
            return True
        return False

    def resolve_egress():
        nonlocal egress, blocked, egress_resolved
        if not egress_resolved:
            egress, blocked, state.proxy_heal = web_proxy.resolve_run(clock=clock, host_dir=settings.active_dir)
            egress_resolved = True
        return blocked

    def open_fetcher():
        nonlocal fetcher
        if fetcher is None:
            fetcher = Fetcher(active_settings, audit, clock, egress=egress, public_scope=True, policy=COLLECTION)
            fetcher.dispatch_guard = lambda delay: not router.dispatch_stop(delay=delay)
            fetcher.discover_links = True
            if facts_only:
                fetcher.facts_only = True
        return None

    def fetch_page(job_key, job):
        from .targets import branch_destination
        identity_mode = job.get('identity_mode')
        scope = job['scope_domains'] & {registrable_domain(job_key)}

        def url_allowed(url):
            return (fetch_url_allowed(url, scope_domains=scope, testing=testing)
                    and published_priority.allowed(job, url, gaps))

        fetch_options = {'preserve_path': True} if job['discovery_url'] else {}
        fetched = fetcher.fetch(job['url'], subpage=bool(job.get('discovered_subpage')),
                                url_allowed=url_allowed, **fetch_options)
        if fetched.outcome == 'cap_reached':
            return {'stop': 'active_body_cap', 'disposition': 'cap_reached'}
        seen_at = kst_now(clock).isoformat()
        state.data['counts']['pages'] += 1
        state.save()
        from ..source_revocations import CONFIRMED
        reason = getattr(fetched, 'denial_code', '')
        if not reason:
            disposition, text = classify_page(fetched, scope)
            reason = getattr(fetched, 'denial_code', '')
            if reason in CONFIRMED:
                from ..source_revocations import record
                record(fetcher.host_policy.db, (job_key, fetched.url), reason)
        if reason:
            disposition, text = 'denied', None
        if reason in CONFIRMED and getattr(fetched, 'request_role', 'body') in ('', 'body'):
            with history:
                revocations.revoke_target(history, job_key, reason)
            denied.add((job_key, *identity(job)))
        try:
            final = canonical_requested_url(fetched.url or job['url'], testing=testing, identity_mode=identity_mode)
        except ValueError:
            final = job_key
            disposition, text = 'denied', None
        if (not published_priority.allowed(job, fetched.url or job['url'], gaps)
                or not branch_destination(job, job_key, final)):
            disposition, text = 'denied', None
        auth = job['source_authorization']
        authorization = validated_authorization(
            job['url'], final, {**auth, 'final_url': final} if auth and
            registrable_domain(final) in scope else None, job['domains'], testing=testing)
        if disposition == 'ready' and authorization:
            from .source_metrics import count
            count('controls')
        transient = fetched.reason in ('host_backoff', 'resource_hold', 'robots_pending',
                                       'robots_unavailable', 'robots_redirect')
        if (disposition in ('blocked', 'login_wall') and fetched.ok and fetched.status is not None
                and not transient and fetched.status not in BACKOFF_STATUSES):
            for denied_url in {job['url'], fetched.url} - {None, ''}:
                fetcher._refuse(denied_url, disposition)
        if fetched.status not in BACKOFF_STATUSES and not transient:
            remember_web_target_block(history, job['url'], disposition, status=fetched.status,
                                      final_url=fetched.url or job['url'],
                                      clock=clock, testing=testing, identity_mode=identity_mode)
        if disposition != 'ready':
            remember_web_target_observation(
                history, job['url'], disposition, scope=scope_id, content_hash=fetched.content_hash or None,
                observed_at=seen_at, testing=testing, identity_mode=identity_mode)
        page = dict(fetched=fetched, disposition=disposition, text=text, source_authorization=authorization,
                    final_url=final, seen_at=seen_at, transient=transient)
        if fetched.outcome == 'error' and fetched.reason == 'proxy_unavailable':
            page['stop'] = 'proxy_unavailable'
        return page

    def same_request(left, right):
        return all(left.get(k) == right.get(k) for k in (
            'url', 'venue_id', 'venue_key', 'source_authorization', 'identity_mode', 'discovery_url',
            'discovered_subpage', 'domains', 'scope_domains'))

    def fetch_evidence(key, job):
        # Reconfirmation runs before normal extraction. Drain higher tiers
        # through the same cache first so a historical claim cannot jump them.
        while priority and (key, *identity(job)) not in approved:
            first = next(iter(priority))
            if published_priority.tier(priority[first], gaps) >= published_priority.tier(job, gaps):
                break
            page = cached_fetch(first, priority.pop(first))
            if page and page.get('stop'):
                return page
        return cached_fetch(key, job)

    def cached_fetch(key, job):
        if router.dispatch_stop():
            return {'stop': 'model_unavailable', 'disposition': 'error'}
        if key in fetched_pages:
            prior, page = fetched_pages[key]
            # The response may have been revoked through another alias since
            # it was cached. Require both endpoints before reusing it.
            cached = dict(job, final_url=page.get('final_url'))
            return page if same_request(prior, job) and not revocations.blocked(history, cached, scope_id) else None
        if revocations.blocked(history, job, scope_id):
            return None
        if key in scheduled and not same_request(scheduled[key], job):
            return None
        if cooling(key, job.get('identity_mode')):
            return None
        if resolve_egress():
            return {'stop': 'proxy_unavailable', 'disposition': 'error'}
        open_fetcher()
        page = fetch_page(key, job)
        fetched_pages[key] = job, page
        return page

    try:
        history = claim_connect(settings.data_dir)
        history.audit_dir = settings.active_dir
        reopened = {} if targets_path is not None else reopen_non_news_robots_holds(history, ledger, state, clock, testing)
        if any(reopened.values()):
            logging.getLogger(__name__).info('%s', json.dumps({'event': 'robots_hold_maintenance', **reopened}))
        prune_web_target_blocks(history, clock=clock)
        scope_id = deterministic_id('web-target-file', str(path)) if targets_path else 'default'
        grants = WebGrants(history, scope_id, complete=complete, testing=testing,
                           disabled={(row['venue_id'], row['venue_key']) for row in disabled})
        from . import revocations
        with history:
            revocations.enforce(history, assembled['directory_domains'])
        denied = revocations.denied_bindings(history, scope_id)
        held_searches = set(gaps) | {(venue_id, key) for _, venue_id, key in denied}
        for target in targets:
            if any(revocations.target_revoked(history, canonical_requested_url(url, testing=testing), scope_id)
                   for url in target['urls']):
                held_searches.add(identity(target))
        needs_search = active is not None and any(identity(t) not in held_searches and search_specs(t) for t in targets)
        jobs, notes = resolve_jobs(
            targets,
            search=search if search is not None or not needs_search else _default_search(active_settings.data_dir, router),
            db=active if active is not None or search is None else audit,
            clock=clock,
            testing=testing,
            lead_cache=grants.search_urls, no_search=held_searches,
        )
        unsafe += sum(note['disposition'] == 'unsafe_url_skipped' for note in notes)
        last_fetched, unchanged = web_target_history(history, clock=clock, testing=testing, scope=scope_id)
        notes.extend({'url': '', 'disposition': note['code']} for note in planning_notes)
        completed = runtime.web_completed(ledger, state, testing=testing, scope=scope_id)
        scheduled = {}
        waiting, reviews = reconfirm.holds(ledger, kst_now(clock)) if facts_only else (set(), set())
        eligible, eligibility_notes, unsafe_jobs = eligible_jobs(jobs, grant_scope=scope_id, testing=testing)
        notes.extend(eligibility_notes)
        unsafe += unsafe_jobs
        grants.reconcile(eligible, assembled if not targets_path else None, reviews)
        denied = revocations.denied_bindings(history, scope_id)
        eligible = [j for j in eligible if (j['requested_url'], *identity(j)) not in denied
                    and not revocations.blocked(history, j, scope_id)]
        if facts_only:
            from .official_review import evidence_gaps
            from .promotion import revalidate_bindings

            initial = store.read_claims(history)
            cohort = {c['claim_id'] for c in initial if c['extraction_method'] == 'rules' and not c['model_confirmed']}
            if complete and assembled.get('resolved'):
                revalidate_bindings(initial, assembled['authorization'], testing=testing)
                approved, due, assessment = evidence_gaps(history, assembled, initial, assembled['resolved'],
                                                          assembled['assessment_at'])
                progress = {'approved_total': assessment['approved'], 'approved_blocked': assessment['blocked'],
                            'approved_gaps': len(approved), 'approved_due': len(due)}
        pages = list(notes[:PAGE_SAMPLE])
        extraction = WebExtraction(history, ledger, state, router, sample)
        extraction.answers = answers
        if facts_only and not targets_path:
            extraction.grants = grants
        # The complete inventory still backs existing receipts. Only approved
        # roots may enter dispatch, including retry and reconfirmation parents.
        eligible = published_priority.dispatch_jobs(eligible, gaps)
        eligible.sort(key=lambda j: ((j['requested_url'], *identity(j)) not in approved,
                                     published_priority.tier(j, gaps)))
        for job in eligible:
            url = job['requested_url']
            if not job['dispatchable']:
                continue
            key = (url, *identity(job))
            if key in approved and not job['source_authorization']:
                continue
            if key in due or key in grants.pending:
                completed.discard(url)
            if cooling(url) or url in completed or key in waiting:
                continue
            if url in scheduled:
                if ((url, *identity(scheduled[url])) in approved
                        or published_priority.tier(scheduled[url], gaps) < published_priority.tier(job, gaps)
                        or job['seed_url'] or not scheduled[url]['seed_url']):
                    continue
                # A manual or gap URL owns this fetch even if the seed ranked first.
                del scheduled[url]
            scheduled[url] = {**job, 'depth': 0}
        # A child discovered before a crash can be resumed using its currently
        # authorized parent, even when that parent already completed today.
        parents = {}
        for job in eligible:
            auth = job['source_authorization']
            if auth:
                parents[(auth['requested_url'], job['venue_id'], job['venue_key'])] = job
        for key, venue_id, venue_key, parent_url, fetch_url, identity_mode in ledger.execute(
                '''SELECT requested_url,venue_id,venue_key,parent_url,fetch_url,identity_mode
                   FROM extraction_retries WHERE (retry_at<=? OR retry_state!='pending')
                   AND parent_url IS NOT NULL AND scope=?''',
                (kst_now(clock).isoformat(), scope_id)):
            # Approved subpages already have their own explicit root jobs.
            if (venue_id, venue_key) in gaps:
                continue
            if ((key, venue_id, venue_key) in denied or revocations.target_revoked(history, key, scope_id)
                    or key in scheduled or key in completed or cooling(key, identity_mode)):
                continue
            parent = parents.get((parent_url, venue_id, venue_key))
            if (parent and registrable_domain(key) == registrable_domain(parent_url)
                    and domain_allowed(key, parent['domains'])
                    and fetch_url_allowed(fetch_url, scope_domains={registrable_domain(key)}, testing=testing)
                    and canonical_requested_url(fetch_url, testing=testing, identity_mode=identity_mode) == key):
                scheduled[key] = {**parent, 'url': fetch_url, 'parent_url': parent_url, 'depth': 1,
                                  'source_authorization': None, 'discovered_subpage': True, 'identity_mode': identity_mode}
        queues = {(tier, unchanged_page): OrderedDict()
                  for tier in range(3) for unchanged_page in (False, True)}
        for url, job in scheduled.items():
            # Canonical keys deduplicate work; explicit receipt URLs retain
            # their existing identity (including a trailing slash).
            unchanged_page = digest(url) in unchanged
            if unchanged_page:
                deferred_urls.add(url)
            queues[published_priority.tier(job, gaps), unchanged_page][url] = job
        # Soft deferral and seed rotation operate within each Finder tier.
        priority = OrderedDict()
        for tier in (0, 1):
            for unchanged_page in (False, True):
                priority.update(_rotate_seed_jobs(queues[tier, unchanged_page], last_fetched))
        pending = priority | _rotate_seed_jobs(queues[2, False], last_fetched)
        deferred = _rotate_seed_jobs(queues[2, True], last_fetched)
        if facts_only:
            roots = [(url, job) for url, job in scheduled.items() if (url, *identity(job)) in approved]
            fetch_start = clock.monotonic()
            for url, job in roots:
                page = cached_fetch(url, job)
                if page and page.get('stop'):
                    break
            timings['approved_fetch'] = max(0, int(clock.monotonic() - fetch_start))
            reconfirm_start = clock.monotonic()
            summary = reconfirm.run(history, ledger, grants, targets, eligible, waiting, settings.data_dir,
                                    clock, router, fetch_evidence, answers, gaps,
                                    approved=approved, before_bulk=extract_approved)
            timings['reconfirm'] = max(0, int(clock.monotonic() - reconfirm_start))
            # Starvation warns when selected work existed but zero attempts were
            # made for a non-model/config stop. quota / model_unavailable /
            # model_budget_exhausted (model held) and disabled /
            # single_provider_required (selected is 0) legitimately explain zero
            # attempts; empty / active_body_cap / proxy_unavailable mean
            # selected work was never dispatched. The detailed zero-attempt
            # cause is always carried by cohort_attribution.
            if reconfirm.starved(summary):
                summary['reconfirm_starved'] = True
                summary['reconfirm_starved_reason'] = reconfirm.STARVED_REASON
            fetched_approved = {url for url, (j, page) in fetched_pages.items()
                                if (url, *identity(j)) in approved and 'fetched' in page}
            progress['approved_scheduled'] = len(fetched_approved.union(url for url, _ in roots))
            progress['approved_fetched'] = len(fetched_approved)
            progress['approved_deferred'] = len(approved) - len(offered - deferred_approved)
            # Even a completed root or discovered child can change during recovery.
            for url, (job, page) in fetched_pages.items():
                if page['disposition'] != 'ready' or url in pending or url in deferred or url in offered:
                    continue
                content = digest(page_text(page['text']).replace('\n', ' '))
                prior = store.stored_receipt(history, 'web', job['url'], content)
                if not prior or prior['final_url'] != page['final_url']:
                    completed.discard(url)
                    pending[url] = {**job, 'depth': int(bool(job.get('parent_url')))}
        if not targets:
            return finish_web(_base('no_targets', 'no_targets', success=False, collected=False, mode='web'))
        if reason := router.dispatch_stop(extraction.reason):
            return finish_web(_base('partial', reason, success=False, collected=extraction.added > 0, mode='web', pages=pages))
        if not pending and not deferred and skipped:
            return finish_web(_base('done', 'recent_block_skipped', success=True, collected=False, mode='web', pages=notes))
        if not pending and not deferred and unsafe and not eligible:
            return finish_web(_base('stopped', 'unsafe_url_skipped', success=False, collected=False, mode='web', pages=notes))
        if not pending and not deferred and any(job['dispatchable'] for job in eligible):
            return finish_web(_base('already_complete', 'already_complete', success=True, collected=False, mode='web', pages=notes))
        if not pending and not deferred:
            reason = notes[0]['disposition'] if notes else 'no_urls'
            return finish_web(_base('stopped', reason, success=False, collected=False, mode='web', pages=notes))
        if resolve_egress():
            return finish_web(_base('stopped', blocked, success=False, collected=False, mode='web', pages=notes))
        proposal_evidence = []
        stop_reason = None
        bulk_start = clock.monotonic()
        try:
            with ExitStack() as stack:
                if not facts_only:
                    leases = stack.enter_context(closing(open_leases(settings.active_dir)))
                    stack.enter_context(RunLock(leases, active_settings.data_dir, 'collect-web', clock=clock))
                open_fetcher()
                try:
                    attempted, children = set(), {}
                    while pending or deferred:
                        if halted := router.dispatch_stop(stop_reason or extraction.reason):
                            stop_reason = halted
                            break
                        job_key, job = (pending or deferred).popitem(last=False)
                        identity_mode = job.get('identity_mode')
                        if ((job_key, *identity(job)) in denied or revocations.blocked(history, job, scope_id)
                                or job_key in completed or job_key in attempted
                                or (job_key not in fetched_pages and cooling(job_key, identity_mode))):
                            continue
                        attempted.add(job_key)
                        prior, page = fetched_pages.pop(job_key, (None, None))
                        if prior is None or not same_request(prior, job):
                            page = fetch_page(job_key, job)
                        if page.get('stop') == 'active_body_cap':
                            stop_reason = 'active_body_cap'
                            break
                        if page['disposition'] == 'ready' and revocations.blocked(
                                history, dict(job, final_url=page['final_url']), scope_id):
                            continue
                        fetched, disposition = page['fetched'], page['disposition']
                        authorization, seen_at = page['source_authorization'], page['seen_at']
                        transient = page['transient']
                        proxy_outage = page.get('stop') == 'proxy_unavailable'
                        target_key = (job['venue_id'], job['venue_key'])
                        if (target_key not in gaps and job['depth'] == 0
                                and (authorization or not complete and job.get('manual_followup'))
                                and fetched.outcome == 'ok'
                                and disposition in ('ready', 'empty_body')
                                and children.get(target_key, 0) < SUBPAGE_MAX):
                            fresh_children, deferred_children = [], []
                            slots = SUBPAGE_MAX - children.get(target_key, 0)
                            for fetch_url in select_subpages(fetched.content, fetched.url or job['url'],
                                                             job['domains'], testing=testing, limit=None, links=fetched.links):
                                child_key = canonical_requested_url(fetch_url, testing=testing, identity_mode=LINK_IDENTITY)
                                if ((child_key, *target_key) in denied or revocations.target_revoked(history, child_key, scope_id)
                                        or child_key in completed or child_key in attempted
                                        or cooling(child_key, LINK_IDENTITY)
                                        or (child_key, *target_key) in waiting):
                                    continue
                                if digest(child_key) in unchanged:
                                    deferred_children.append((child_key, fetch_url, deferred))
                                else:
                                    fresh_children.append((child_key, fetch_url, pending))
                                if len(fresh_children) == slots:
                                    break
                            selected = (fresh_children + deferred_children)[:slots]
                            follow = []
                            for child_key, fetch_url, queue in selected:
                                # Promote an explicit job without losing its exact-URL
                                # authorization or request mode. A queued deferred job
                                # also keeps its place within the deferred queue.
                                child = queue.get(child_key)
                                if child is None:
                                    from .source_metrics import count
                                    count('children', job_key, fetch_url)
                                    child = {**job, 'url': fetch_url, 'source_authorization': None,
                                             'parent_url': job_key, 'discovered_subpage': True,
                                             'identity_mode': LINK_IDENTITY}
                                    runtime.retry_web(ledger, {**child, 'requested_url': child_key},
                                                      clock, 'pending_fetch')
                                queue[child_key] = {**child, 'depth': 1}
                                if queue is deferred:
                                    deferred_urls.add(child_key)
                                else:
                                    follow.append(child_key)
                            for child_key in reversed(follow):
                                pending.move_to_end(child_key, last=False)
                            children[target_key] = children.get(target_key, 0) + len(selected)
                        if disposition != 'ready':
                            if facts_only and disposition == 'error' and fetched.status not in (404, 410):
                                runtime.retry_web(ledger, {**job, 'requested_url': job_key},
                                                  clock, 'transport_retry', delay=600)
                                stop_reason = 'transport_retry_pending'
                            elif not proxy_outage and fetched.status not in BACKOFF_STATUSES and not transient:
                                runtime.complete_web(ledger, state.data['day'], job_key, disposition, venue=target_key, scope=scope_id)
                            sample(job['url'], disposition)
                            continue
                        row = evidence_row(job_key, job, page)
                        proposal_evidence.extend(inspect_page(
                            row, fetched, observed_at=seen_at, disposition=disposition))
                        if job_key not in offered:
                            extraction.offer(row)
                    extraction.flush()
                finally:
                    fetcher.close()
                    fetcher = None
        except ActiveBusy:
            return finish_web(_base('deferred', 'active_busy', success=False, collected=False,
                                    mode='web', pages=pages))
        timings['bulk_extract'] = max(0, int(clock.monotonic() - bulk_start))
        if proposal_evidence:
            try:
                write_proposals(settings, proposal_evidence, day=kst_now(clock).date().isoformat())
            except (CollectError, OSError):
                # Proposals are a side artifact; never abort extraction of pages
                # that were already fetched and passed every guard.
                pages.append({'url': '', 'disposition': 'proposals_invalid'})
        state.save()
        reason = stop_reason or extraction.reason
        return finish_web(_base('partial' if reason else 'done', reason or 'ok', success=reason is None,
                                collected=extraction.added > 0, mode='web', pages=pages))
    except (sqlite3.Error, ValueError, TypeError):
        raise CollectError('state_corrupt') from None
    finally:
        if fetcher is not None:
            fetcher.close()
        if history is not None:
            history.close()


def run_ingest(settings, *, inbox_file=None, clock=None, session=None, qwen_session=None):
    clock = clock or Clock()
    mode = 'instagram'
    try:
        _prepare_dir(settings.data_dir)
        _prepare_dir(settings.inbox)
        with ProcessLock(settings.data_dir / 'daemon.lock'):
            codex_exec.schedule_recovery(settings.active_dir)
            return _run_ingest(settings, inbox_file=inbox_file, clock=clock, session=session, qwen_session=qwen_session)
    except CollectorBusy:
        return public_result(_base('already_running', 'already_running', success=False, collected=False, mode=mode))
    except CollectError as error:
        return public_result(_base('error', error.reason, success=False, collected=False, mode=mode))


def _select_inbox(settings, inbox_file):
    inbox = settings.inbox.resolve()
    if inbox_file is None:
        files = sorted(path for path in inbox.glob('*.jsonl') if path.is_file() and not path.is_symlink())
        if not files:
            return None
        if len(files) > 1:
            raise CollectError('input_ambiguous')
        return files[0]
    from .config import outside
    path = outside(inbox_file)
    if path.is_symlink() or not path.is_file() or inbox not in path.parents:
        raise CollectError('input_outside_inbox')
    return path


def _run_ingest(settings, *, inbox_file, clock, session, qwen_session):
    state = State(settings.data_dir, clock, active_dir=settings.active_dir)
    if state.halted():
        return _finish(state, _base('halted_today', state.data['halt']['reason'], success=False, collected=False, mode='instagram'), clock)
    if not within_window(clock):
        return _finish(state, _base('outside_window', 'outside_window', success=False, collected=False, mode='instagram'), clock)
    flag = security_flag(settings.inbox / 'security_halt.json')
    if flag:
        state.halt(flag)
        return _finish(state, _base('halted', flag, success=False, collected=False, mode='instagram'), clock)
    watchlist_path = settings.data_dir / 'watchlist.json'
    if not watchlist_path.exists():
        return _finish(state, _base('error', 'watchlist_missing', success=False, collected=False, mode='instagram'), clock)
    try:
        entries = load_watchlist(watchlist_path)
        path = _select_inbox(settings, inbox_file)
    except CollectError as error:
        return _finish(state, _base('error', error.reason, success=False, collected=False, mode='instagram'), clock)
    if path is None:
        return _finish(state, _base('no_batch', 'no_batch', success=False, collected=False, mode='instagram'), clock)
    if path.stat().st_size > 256_000:
        return _finish(state, _base('error', 'input_invalid', success=False, collected=False, mode='instagram'), clock)
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeError):
        return _finish(state, _base('error', 'input_invalid', success=False, collected=False, mode='instagram'), clock)
    if not lines or len(lines) > 100 or any(len(line) > 24_000 for line in lines):
        return _finish(state, _base('error', 'input_invalid', success=False, collected=False, mode='instagram'), clock)
    remaining = IG_READ_MAX - state.data['counts']['ig_reads']
    if len(lines) > remaining:
        return _finish(state, _base('stopped', 'ig_quota', success=False, collected=False, mode='instagram'), clock)
    documents, rejected, halt = parse_batch(lines, entries, clock)
    if halt:
        state.halt(halt)
        path.unlink()
        return _finish(state, _base('halted', halt, success=False, collected=False, mode='instagram'), clock)
    if not documents:
        path.unlink()
        reason = next(iter(rejected), 'input_invalid')
        return _finish(state, _base('done', reason, success=True, collected=False, mode='instagram', rejections=rejected), clock)
    if not credentials_present(clock):
        return _finish(state, _base('error', 'missing_credentials', success=False, collected=False, mode='instagram'), clock)
    try:
        pages, claims = _extract_summaries(documents, settings=settings, state=state, session=session,
                                          qwen_session=qwen_session, clock=clock)
    except CollectError as error:
        reason = error.reason if error.reason in RETRYABLE else 'runtime_error'
        return _finish(state, _base('partial', reason, success=False, collected=False, mode='instagram'), clock)
    path.unlink()
    short = max(0, 10 - state.data['counts']['ig_reads'])
    reason = 'ok' if not short else 'below_target'
    return _finish(state, _base('done', reason, success=True, collected=claims > 0, mode='instagram', pages=pages, rejections=rejected), clock)


def _review_result(report):
    """Keep deterministic IDs usable while redacting external evidence strings."""
    identifier_keys = {'venue_id', 'claim_id', 'claim_ids', 'newest_claim_ids', 'supporting_claim_ids',
                       'eligible_supporting_claim_ids', 'current_supporting_claim_ids', 'candidate_id', 'conflict_id',
                       'policy_fingerprint', 'assessment_fingerprint', 'assessment_digest', 'content_hash'}
    identifier_keys.update({'change_id', 'change_ids', 'observation_id', 'observation_ids',
                           'event_id', 'event_ids', 'old_observation_id', 'new_observation_id',
                           'predecessor_observation_id', 'predecessor_claim_id', 'source_observation_id',
                           'source_claim_id', 'target_fingerprint', 'event_digest', 'artifact_sha256',
                           'manifest_sha256', 'latest_change_ids'})

    def clean(value, key=None):
        if isinstance(value, str):
            if value.startswith(('https://', 'http://')):
                try:
                    parsed = urlsplit(value)
                    if parsed.username or parsed.password:
                        return '[redacted_url]'
                except ValueError:
                    return '[redacted_url]'
            return value if key in identifier_keys and re.fullmatch(r'[0-9a-f]{64}', value) else strip_pii(value)
        if isinstance(value, list):
            return [clean(item, key) for item in value]
        if isinstance(value, dict):
            return {name: clean(item, name) for name, item in value.items()}
        return value

    blob = json.dumps(clean(report), ensure_ascii=False)
    for secret in secrets():
        blob = blob.replace(secret, '[redacted]')
    return json.loads(blob)


def _review_error(reason):
    return {'state': 'error', 'reason': reason, 'claims': [], 'conflicts': [],
            'fact_candidates': [], 'facts': [], 'rights': 'internal_review_only', 'auto_publish_to_site': False}


def _assess_review(db, policy, clock, **inputs):
    from .promotion import assess
    from .store import read_claims, stored_candidates
    return assess(read_claims(db), stored_candidates(db), policy, now=kst_now(clock), **inputs)


def _explicit_inputs(settings, policy, now, testing=False):
    # An approval file describes reviewer decisions. Only a complete snapshot
    # can establish that an old ownership binding is still current.
    inventory = assemble_targets(settings, now=now, testing=testing, committed_snapshot=True,
                                 include_watchlist=False, resolved=policy)
    complete = inventory['db_status'] == 'ok' and inventory['targets_status'] != 'invalid'
    return dict(review_directories=inventory['directory_domains'], review_complete=complete,
                review_authorization=inventory['authorization'] if complete else None,
                venues=inventory['recorded_venues'], testing=testing)


def _persist_review(settings, policy, clock, *, inventory=None, testing=False):
    """Caller holds daemon.lock. Claims were committed independently."""
    from .store import connect_readonly, persist_candidates
    with closing(claim_connect(settings.data_dir)) as db, db:
        db.audit_dir = settings.active_dir
        db.execute('BEGIN IMMEDIATE')
        if inventory is None:
            inputs = _explicit_inputs(settings, policy, kst_now(clock), testing)
            from .revocations import enforce
            enforce(db, inputs['review_directories'])
            report = _assess_review(db, policy, clock, **inputs)
        else:
            # Grant reconciliation commits on its own connection. Keep it on
            # the snapshot so candidate writes stay in the live transaction.
            snapshot = connect_readonly(settings.data_dir)
            if snapshot is None:
                raise CollectError('state_corrupt')
            with closing(snapshot):
                snapshot.audit_dir = settings.active_dir
                inputs = snapshot_assessment_inputs(snapshot, inventory, clock=clock, testing=testing)
                report = _assess_review(snapshot, policy, clock, **inputs)
        changed = persist_candidates(db, report['fact_candidates'], at=kst_now(clock).isoformat())
    return report, changed


def _promote_after_web(settings, clock, *, targets_path, testing, resolution=None, now=None):
    # An ad hoc target file cannot authorize or retire candidates for other scopes.
    if targets_path is not None:
        return {'reason': 'promotion_adhoc_targets'}
    diagnostic = {}
    now = now or kst_now(clock)
    try:
        policy, diagnostic = resolution or automatic_policy(settings, today=now.date())
        if 'reason' in diagnostic:
            return diagnostic
        inventory = current_inventory(settings, now=now, testing=testing, resolved=policy)
    except CollectError as error:
        return {**diagnostic, 'reason': error.reason}
    try:
        _, changed = _persist_review(settings, policy, clock, inventory=inventory, testing=testing)
        return {**diagnostic, 'reason': 'ok', 'changed_candidates': changed}
    except Exception:
        # This side failure must preserve web results, handoff and committed claims.
        return {**diagnostic, 'reason': 'promotion_write_failed'}


def run_report(settings, *, policy_path=None, clock=None, testing=False):
    """Read-only, including missing databases and pre-provenance schemas."""
    from .promotion_policy import load_policy
    from .promotion import assess
    from .store import connect_readonly, read_claims
    clock = clock or Clock()
    now = kst_now(clock)
    diagnostic = {'reason': 'ok'}
    try:
        if policy_path is None:
            policy, warning = automatic_policy(settings, today=now.date())
            diagnostic.update(warning)
        else:
            policy = load_policy(policy_path, today=now.date())
        with ExitStack() as stack:
            db = connect_readonly(settings.data_dir)
            if db is not None:
                db.audit_dir = settings.active_dir
                stack.enter_context(closing(db))
            inputs = {}
            if db is not None and policy_path is not None:
                inputs = _explicit_inputs(settings, policy, now, testing)
            if db is not None and policy_path is None:
                try:
                    inventory = current_inventory(settings, now=now, testing=testing, committed_snapshot=True)
                except CollectError as error:
                    diagnostic['reason'] = error.reason
                else:
                    inputs = snapshot_assessment_inputs(db, inventory, clock=clock, testing=testing)
            if diagnostic['reason'] == 'ok':
                report = _assess_review(db, policy, clock, **inputs)
            else:
                # Comparable observations remain visible while authorization is unavailable.
                report = assess(read_claims(db), [], load_policy(), now=now)
            from .changes import change_report
            from .change_feeds import manifest_status
            changes = change_report(db)
            changes['manifest'] = manifest_status(settings.data_dir, expected_watermark=changes['events'])
            report['changes'] = changes
        return _review_result({**report, **diagnostic, 'state': 'ok', 'at': now.isoformat()})
    except CollectError as error:
        return _review_error(error.reason)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return _review_error('state_corrupt')


def run_reconcile_report(settings):
    from .store import connect_readonly, reconcile_report
    try:
        db = connect_readonly(settings.data_dir)
        try:
            return reconcile_report(db)
        finally:
            if db:
                db.close()
    except CollectError as error:
        return {'state': 'error', 'reason': error.reason}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return {'state': 'error', 'reason': 'state_corrupt'}


def run_promote(settings, *, policy_path, dry_run=False, clock=None):
    """Explicit local review gate. Never touches active/twin state or sources."""
    from .promotion_policy import load_policy
    clock = clock or Clock()
    if dry_run:
        return {**run_report(settings, policy_path=policy_path, clock=clock), 'dry_run': True}
    try:
        policy = load_policy(policy_path, today=kst_now(clock).date())
        _prepare_dir(settings.data_dir)
        with ProcessLock(settings.data_dir / 'daemon.lock'):
            report, changed = _persist_review(settings, policy, clock)
        return _review_result({**report, 'state': 'ok', 'dry_run': False,
                               'changed_candidates': changed, 'at': kst_now(clock).isoformat()})
    except CollectorBusy:
        return _review_error('already_running')
    except CollectError as error:
        return _review_error(error.reason)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return _review_error('state_corrupt')


def run_status(settings, *, clock=None):
    clock = clock or Clock()
    status_path = settings.data_dir / 'status.json'
    if not status_path.exists() or status_path.is_symlink():
        return public_result(_base('idle', 'idle', success=False, collected=False, mode='status'))
    try:
        if status_path.stat().st_size > 1_000_000:
            raise ValueError
        data = json.loads(status_path.read_bytes().decode())
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return public_result(_base('error', 'state_corrupt', success=False, collected=False, mode='status'))
    data['mode'] = 'status'
    data['at'] = data.get('at') or kst_now(clock).isoformat()
    return public_result(data)


def load_settings(**kwargs):
    return CollectSettings(**kwargs)


def _change_targets(settings, targets_path=None, *, testing=False, clock=None, resolved=None, now=None):
    from .targets import parse_targets
    if not targets_path:
        assembled = assemble_targets(settings, now=now or kst_now(clock), testing=testing, include_watchlist=False, resolved=resolved)
        if assembled['targets_status'] == 'invalid' or assembled['db_status'] != 'ok':
            return None
        return assembled['authorization']
    try:
        return parse_targets(Path(targets_path), testing=testing)
    except CollectError:
        return None


def _current_grants(db, settings, *, testing=False, clock=None, resolved=None, now=None, restored=None):
    from . import revocations
    from .diagnostic_db import ledger
    now = now or kst_now(clock or Clock())
    db.audit_dir = settings.active_dir
    inventory = assemble_targets(settings, now=now, testing=testing, include_watchlist=False, resolved=resolved)
    with db:
        revocations.enforce(db, inventory['directory_domains'])
    if inventory['targets_status'] == 'invalid' or inventory['db_status'] != 'ok':
        return None
    with ledger(settings.active_dir / 'collect-runtime.sqlite3') as runtime_db:
        _, reviews = reconfirm.holds(runtime_db, now)
    targets = inventory['authorization']
    grants = WebGrants(db, 'default', complete=True, disabled=set(), testing=testing)
    jobs, _ = resolve_jobs(targets, search=None, db=None, clock=clock, testing=testing, lead_cache=grants.search_urls)
    eligible, _, _ = eligible_jobs(jobs, grant_scope='default', testing=testing)
    grants.reconcile(eligible, inventory, reviews, recovery=True)
    if restored is not None:
        restored.update(grants.restored)
    with db:
        revocations.retire_changes(db)
    return targets


def _change_cycle(settings, *, targets_path=None, testing=False, export=True, rebaseline=False, clock=None, resolved=None, now=None, restored=None):
    """Caller holds daemon.lock. Side failures never invalidate collection."""
    from . import changes
    from .change_feeds import export_changes
    db = None
    try:
        if targets_path is not None:
            # Temporary input has no authority over the default publication scope.
            return {'reason': 'adhoc_targets_local_order', 'processed': 0}
        db = claim_connect(settings.data_dir)
        db.audit_dir = settings.active_dir
        targets = _current_grants(db, settings, testing=testing, clock=clock, resolved=resolved, now=now, restored=restored)
        if targets is None:
            return {'reason': 'targets_invalid', 'processed': 0}
        elif changes.needs_rebaseline(db) and not rebaseline:
            result = changes.process_pending(db, targets, testing=testing)
        elif rebaseline:
            result = changes.rebaseline(db, targets, testing=testing)
        else:
            changes.bootstrap_baselines(db, targets, testing=testing)
            result = changes.process_pending(db, targets, testing=testing)
        if export:
            exported = export_changes(db, settings.data_dir)
            result['export'] = exported
            if exported['reason'] == 'export_failed':
                result['reason'] = 'export_failed'
        return result
    except Exception:
        return {'reason': 'detector_error'}
    finally:
        if db:
            db.close()


def run_detect_changes(settings, *, dry_run=False, rebaseline=False):
    from .changes import change_report, rebaseline_candidates
    from .store import connect_readonly
    if dry_run:
        db = connect_readonly(settings.data_dir)
        try:
            result = change_report(db)
            if rebaseline:
                result['would_reseed'] = len(rebaseline_candidates(db, _change_targets(settings)))
            return _review_result({**result, 'state': 'ok', 'dry_run': True,
                                   'would_rebaseline': rebaseline,
                                   'rights': 'internal_review_only', 'auto_publish_to_site': False})
        finally:
            if db:
                db.close()
    try:
        _prepare_dir(settings.data_dir)
        with ProcessLock(settings.data_dir / 'daemon.lock'):
            result = _change_cycle(settings, rebaseline=rebaseline)
        return _review_result({**result, 'state': 'ok' if result['reason'] in ('ok', 'no_events') else 'error',
                               'rights': 'internal_review_only', 'auto_publish_to_site': False})
    except CollectorBusy:
        return _review_error('already_running')
    except (CollectError, OSError, ValueError, sqlite3.Error):
        return _review_error('state_corrupt')


def run_export_changes(settings, *, as_of=None):
    from .change_feeds import export_changes
    path = settings.data_dir / 'collector.sqlite3'
    if not path.exists():
        return {'state': 'ok', 'reason': 'no_events', 'rights': 'internal_review_only', 'auto_publish_to_site': False}
    try:
        _prepare_dir(settings.data_dir)
        with ProcessLock(settings.data_dir / 'daemon.lock'):
            db = claim_connect(settings.data_dir)
            try:
                if _current_grants(db, settings) is None:
                    return _review_error('authorization_unavailable')
                result = export_changes(db, settings.data_dir, as_of=as_of)
            finally:
                db.close()
        return _review_result({**result, 'state': 'error' if result['reason'] == 'export_failed' else 'ok',
                               'rights': 'internal_review_only', 'auto_publish_to_site': False})
    except CollectorBusy:
        return _review_error('already_running')
    except (CollectError, OSError, ValueError, sqlite3.Error):
        return _review_error('state_corrupt')
