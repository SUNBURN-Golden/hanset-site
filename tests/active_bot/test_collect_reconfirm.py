"""Offline scheduled backlog tests using synthetic pages and provider envelopes."""
from contextlib import closing
from datetime import datetime, timedelta
import json
import socket
from unittest.mock import Mock

import pytest

from hanset_active import web_proxy
from hanset_active.collect import config, reconfirm, runtime, scheduled, store
from hanset_active.collect.daily_metrics import metrics_valid, RECONFIRM_KEYS
from hanset_active.collect.service import run_web
from hanset_active.util.timeutil import FakeClock, kst_now
from tests.active_bot.test_collect_deepseek import KEY, Response, Session, _envelope, enable_qwen
from tests.active_bot.test_collect_web import WebModel, _fake_workset, _hours_answer


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setenv('HANSET_QWEN_KEY_FILE', str(tmp_path / 'missing-qwen'))
    monkeypatch.setenv('HANSET_DATAGO_KEY_FILE', str(tmp_path / 'missing-datago'))
    monkeypatch.delenv('HANSET_AUTO_PUBLISH', raising=False)
    monkeypatch.setattr(socket.socket, 'connect', lambda *_: pytest.fail('unexpected network'))
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', 'deepseek')
    monkeypatch.setenv('DEEPSEEK_API_KEY', KEY)
    for key in ('RUN_CAP', 'DAILY_BUDGET', 'BATCH_SIZE'):
        monkeypatch.delenv('HANSET_COLLECT_RECONFIRM_' + key, raising=False)


def workset(tmp_path, monkeypatch, n=1, source=None):
    settings, _, urls, pages, fetched = _fake_workset(tmp_path, monkeypatch, n, source=source)
    clock = FakeClock(datetime.fromisoformat('2026-12-22T20:00:00+09:00'))

    def collect(model):
        return run_web(settings, clock=clock, testing=True, admission=object(),
                       session=model, qwen_session=Session())

    result = collect(Session(probe=Response(200, b'{"is_available":false}')))
    assert result['counts']['rules_fallback'] == n
    with closing(runtime.connect(settings.active_dir)) as ledger, ledger:
        ledger.execute('DELETE FROM provider_health')
    fetched.clear()
    clock.sleep(601)
    return settings, clock, collect, urls, pages, fetched


def model(response=lambda items, _: _hours_answer(items)):
    runner = WebModel(response)
    runner.probe = Response(200, b'{"is_available":true}')
    return runner


def test_scheduled_reuses_fetch_and_full_extraction(tmp_path, monkeypatch):
    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch, 3)
    resolve = Mock(return_value=(None, None, web_proxy.new_heal_status()))
    monkeypatch.setattr(web_proxy, 'resolve_run', resolve)
    runner = model()
    result = collect(runner)
    resolve.assert_called_once_with(clock=clock, host_dir=settings.active_dir)
    assert result['success'] and result['reconfirm']['reconfirm_confirmed'] == 3
    assert sorted(fetched) == urls and len(runner.calls) == 1
    with closing(store.connect(settings.data_dir)) as db:
        claims = store.read_claims(db)
        assert len(claims) == 3
        assert all(c['model_confirmed'] and c['extraction_method'] == 'rules' and not c['quote']
                   and c['receipt_disposition'] == 'applied' for c in claims)
        assert db.execute('SELECT count(*) FROM claim_reconciliations').fetchone()[0] == 3
    assert collect(runner)['reconfirm']['reconfirm_attempted'] == 0


def complete(settings, clock, urls):
    with closing(runtime.connect(settings.active_dir)) as ledger:
        for url in urls:
            runtime.complete_web(ledger, kst_now(clock).date().isoformat(), url, 'duplicate')


def test_priority_and_retired_budgets(tmp_path, monkeypatch):
    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch, 3)
    complete(settings, clock, urls)
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_DAILY_BUDGET', '2')
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_RUN_CAP', '1')
    monkeypatch.setattr(reconfirm, 'VENUES', tmp_path / 'venues.json')
    reconfirm.VENUES.write_text(json.dumps({'Sample': {'slug': 'spa'}, 'Hidden': {'slug': 'other', 'published': False}}))
    (settings.data_dir / 'site_slug_map.json').write_text(json.dumps({
        'spa-0002': {'venue_key': 'spa-0002', 'site_slug': 'spa'},
        'spa-0001': {'venue_key': 'spa-0001', 'site_slug': 'other'}}))
    assert reconfirm.published(settings.data_dir) == {('spa-0002', 'spa-0002')}
    runner = model()
    result = collect(runner)
    assert result['state'] == 'already_complete' and fetched[0] == urls[2]
    assert result['reconfirm']['reconfirm_confirmed'] == 3
    assert collect(runner)['reconfirm']['stop'] == 'empty'
    assert len(fetched) == 3 and len(runner.calls) == 1
    with closing(store.connect(settings.data_dir)) as db:
        assert {c['receipt_disposition'] for c in store.read_claims(db)} == {'rules_only'}


@pytest.mark.parametrize('probe,fail_at', [(True, 1), (False, 1), (False, 2)])
def test_quota_stops(tmp_path, monkeypatch, probe, fail_at):
    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch, 3)
    complete(settings, clock, urls)
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_BATCH_SIZE', '1')
    limited = Response(429, b'{}')
    runner = model(lambda items, n: limited if n == fail_at else _hours_answer(items))
    if probe:
        runner.probe = limited
    report = collect(runner)['reconfirm']
    assert report['stop'] == 'quota' and report['reconfirm_failed_by_reason'] == {'quota': 1}
    assert len(runner.probes) == 1 and len(runner.calls) == (0 if probe else fail_at)
    assert len(fetched) == fail_at


@pytest.mark.parametrize('fail_at,status,body', [
    (1, 429, b'{}'),
    (2, 200, b'{"error":{"code":"insufficient_quota"}}'),
])
def test_qwen_quota_stops_without_retry_or_fallback(tmp_path, monkeypatch, fail_at, status, body):
    settings, clock, _, urls, _, fetched = workset(tmp_path, monkeypatch, 3)
    complete(settings, clock, urls)
    enable_qwen(monkeypatch)
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', 'qwen')
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_BATCH_SIZE', '1')
    qwen = model(lambda items, n: Response(status, body) if n == fail_at else _hours_answer(items))
    deepseek = Session()
    result = run_web(settings, clock=clock, testing=True, admission=object(),
                     session=deepseek, qwen_session=qwen)
    report = result['reconfirm']
    assert report['stop'] == 'quota' and report['reconfirm_failed_by_reason'] == {'quota': 1}
    assert report['reconfirm_confirmed'] == fail_at - 1
    assert len(qwen.calls) == len(fetched) == fail_at
    assert not deepseek.probes and not deepseek.calls and not qwen.probes
    assert result['provider'] == {'qwen': fail_at}


def test_partial_batch_changed_source_and_metrics(tmp_path, monkeypatch):
    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch, 5)
    complete(settings, clock, urls)
    pages[urls[0]] += ' Changed'

    def respond(items, _):
        if len(items) == 1:
            return _hours_answer(items)  # Fresh extraction of the changed page.
        rows = json.loads(_hours_answer(items)._body)['choices'][0]['message']['content']
        rows = json.loads(rows)['items']
        rows[0]['claims'] = []
        rows[1]['claims'] = [{}]
        rows[2]['claims'][0]['quote'] = 'absent'
        return _envelope({'items': rows})
    report = collect(model(respond))['reconfirm']
    assert report['reconfirm_confirmed'] == 1
    assert report['reconfirm_failed_by_reason'] == dict(source_changed=1, not_found=1, parse_error=1, grounding_rejected=1)
    with closing(store.connect(settings.data_dir)) as db:
        now = kst_now(clock)
        counts = store.reconfirm_counts(db, bounds=(now.isoformat(), (now + timedelta(hours=1)).isoformat()))
        assert all(report[k] == counts[k] for k in RECONFIRM_KEYS)
        assert metrics_valid(counts, RECONFIRM_KEYS)
        for patch in ({'reconfirm_attempted': 6}, {'reconfirm_confirmed': True}, {'reconfirm_mismatch': -1},
                      {'reconfirm_failed_by_reason': {'invalid': 4}}):
            assert not metrics_valid({**counts, **patch}, RECONFIRM_KEYS)


def test_reservation_recovery_and_revocation(tmp_path, monkeypatch):
    settings, clock, _, _, _, _ = workset(tmp_path, monkeypatch)
    now = kst_now(clock)
    with closing(store.connect(settings.data_dir)) as db, closing(store.connect(settings.data_dir)) as second:
        scope = db.execute('SELECT scope FROM web_receipt_scopes').fetchone()[0]
        queue = list(store.reconfirm_candidates(db, scope, now))
        assert len(store.reserve_reconfirm(db, iter(queue), 'daily', now, 1)) == 1
        assert not store.reserve_reconfirm(second, iter(queue), 'wide', now, 1)
        now += timedelta(hours=1)
        retry = list(store.reconfirm_candidates(second, scope, now))
        assert second.execute("SELECT outcome FROM reconfirm_attempts").fetchone()[0] == 'reserved'
        store.expire_reconfirm(second, now)
        attempt, claim = store.reserve_reconfirm(second, iter(retry), 'wide', now, 1)[0]
        with db:
            db.execute('UPDATE web_receipt_scopes SET binding_current=0')
        store.finish_reconfirm(second, attempt, claim, None, now, None)
        assert not store.read_claims(db)[0]['model_confirmed']
        assert store.reconfirm_counts(db, run_id='daily')['reconfirm_failed_by_reason'] == {'interrupted': 1}
        assert store.reconfirm_counts(db, run_id='wide')['reconfirm_failed_by_reason'] == {'source_unavailable': 1}


def test_limits(monkeypatch):
    assert config.reconfirm_limits() == 6
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_RUN_CAP', '-2')
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_DAILY_BUDGET', 'bad')
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_BATCH_SIZE', '10')
    assert config.reconfirm_limits() == 6


def test_qualified_mismatch_on_applied_receipt(tmp_path, monkeypatch):
    def source(_):
        return '평일 운영시간 06:00-22:00\n주말 운영시간 06:00-22:00\n타투 입장 불가\n' + 'Visitor information. ' * 8

    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch, source=source)
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_BATCH_SIZE', '0')
    tattoo = {'field': 'tattoo_policy', 'value': 'not_allowed', 'quote': '타투 입장 불가'}
    first = model(lambda *_: _envelope({'items': [{'index': 0, 'claims': [tattoo]}]}))
    assert collect(first)['reconfirm']['stop'] == 'disabled'
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_BATCH_SIZE', '2')
    weekend = {'field': 'hours', 'value': {'hours': '06:00-22:00', 'scope': 'weekend'},
               'quote': '주말 운영시간 06:00-22:00'}
    runner = model(lambda *_: _envelope({'items': [{'index': 0, 'claims': [weekend]}]}))
    result = collect(runner)
    assert result['state'] == 'already_complete'
    assert result['reconfirm']['reconfirm_mismatch'] == result['reconfirm']['reconfirm_confirmed'] == 1
    assert len(runner.items) == len(runner.items[0]) == 1
    assert set(runner.items[0][0]) == {'index', 'text'}
    with closing(store.connect(settings.data_dir)) as db:
        hours = [c for c in store.read_claims(db) if c['field'] == 'hours']
        assert all(c['receipt_disposition'] == 'applied' for c in hours)
        assert {c['value']['scope']: c['model_confirmed'] for c in hours} == {'weekday': False, 'weekend': True}
        assert not list(store.reconfirm_candidates(db, 'default', kst_now(clock)))
    assert collect(runner)['reconfirm']['reconfirm_attempted'] == 0


def test_superseded_restored_and_invalid_locator(tmp_path, monkeypatch):
    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch)
    complete(settings, clock, urls)
    with closing(store.connect(settings.data_dir)) as db:
        def mark(disposition):
            with db:
                db.execute("""INSERT INTO claim_reconciliations
                    (claim_id,disposition,at,source_receipt_id,extractor,rules_version)
                    SELECT claim_id,?,?,receipt_id,'rules',rules_version FROM claims""",
                           (disposition, kst_now(clock).isoformat()))
        mark('superseded')
        assert collect(model())['reconfirm']['reconfirm_attempted'] == 0
        mark('restored')
        with db:
            db.execute("""UPDATE claims SET locator_json='{"char_offsets":[0,9999]}'""")
    runner = model()
    assert collect(runner)['reconfirm']['reconfirm_failed_by_reason'] == {'source_unavailable': 1}
    assert not runner.calls and fetched == urls


def test_mapping_ambiguity_and_multi_provider_disabled(tmp_path, monkeypatch):
    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch)
    complete(settings, clock, urls)
    monkeypatch.setattr(reconfirm, 'VENUES', tmp_path / 'venues.json')
    reconfirm.VENUES.write_text(json.dumps({'Sample': {'slug': 'spa'}}))
    (settings.data_dir / 'site_slug_map.json').write_text(json.dumps({
        key: {'venue_key': key, 'site_slug': 'spa'} for key in ('spa-0000', 'spa-0001')}))
    assert reconfirm.published(settings.data_dir) == set()
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', '')
    assert collect(model())['reconfirm']['stop'] == 'single_provider_required'
    assert not fetched


def test_scheduled_daily_and_wide_do_not_repeat(tmp_path, monkeypatch, capsys):
    from hanset_active.collect.promotion import assess
    from hanset_active.collect.promotion_policy import load_policy
    from hanset_active.db import connect

    settings, clock, _, urls, pages, fetched = workset(tmp_path, monkeypatch, 2)
    complete(settings, clock, urls)
    connect(settings.active_dir / 'active.sqlite3').close()
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_DAILY_BUDGET', '1')
    job = scheduled.Scheduled(tmp_path, settings, clock, testing=True)
    runner = model()
    monkeypatch.setattr(scheduled, 'run_web', lambda *a, **kw: run_web(*a, session=runner, **kw))
    day = kst_now(clock).date()
    assert job.collect('daily_collect', kst_now(clock), object())
    assert json.loads(capsys.readouterr().out)['reconfirm']['reconfirm_confirmed'] == 2
    assert job.collect('wide_collect', kst_now(clock), object())
    assert json.loads(capsys.readouterr().out)['reconfirm']['stop'] == 'empty'
    assert len(fetched) == 2 and len(runner.calls) == 1
    job.metrics._capture(day)
    report = job.metrics._report(day, day)
    assert job.metrics._valid_line(report)
    assert report['reconfirm_attempted'] == report['reconfirm_confirmed'] == 2
    assert report['claims_new'] == 2
    with closing(store.connect(settings.data_dir)) as db:
        claims = assess(store.read_claims(db), [], load_policy(), now=kst_now(clock))['claims']
        for claim in claims:
            assert ('model_confirmation_required' in claim['eligibility_reasons']) != claim['model_confirmed']
            assert 'source_not_approved' in claim['eligibility_reasons']


@pytest.mark.parametrize('mode,reason', [('blocked', 'source_unavailable'), ('redirect', 'source_changed')])
def test_block_and_redirect(tmp_path, monkeypatch, mode, reason):
    from hanset_active.fetcher import FetchResult

    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch)
    complete(settings, clock, urls)

    def fetch(_self, url, **kwargs):
        fetched.append(url)
        if mode == 'blocked':
            return FetchResult(url, 'forbidden', status=403)
        return FetchResult(url + '/moved', 'ok', status=200, content_type='text/html',
                           content=f'<main>{pages[url]}</main>'.encode())

    monkeypatch.setattr('hanset_active.collect.service.Fetcher.fetch', fetch)
    runner = model()
    assert collect(runner)['reconfirm']['reconfirm_failed_by_reason'] == {reason: 1}
    assert fetched == urls and not runner.calls
    assert collect(runner)['reconfirm']['reconfirm_attempted'] == 0
    assert fetched == urls


def test_trimmed_context_still_requires_matching_span_hash():
    from hanset_active.collect.web_extraction import rule_claims

    docs = [{'text': 'Visitor information. ' + 'x' * 54 + '\n1일권 20,000원', 'offset': 0}]
    price, = rule_claims(docs)[0]
    assert price['quote'].startswith(' ')
    locator = {**price['locator'], 'grounding': {'version': 1, 'span_hash': store.digest(price['quote'])}}
    assert reconfirm.locate({'quote': '', 'locator_json': json.dumps(locator)}, docs) == docs[0]
    locator['grounding']['span_hash'] = store.digest('unrelated')
    assert reconfirm.locate({'quote': '', 'locator_json': json.dumps(locator)}, docs) is None


def test_missing_index_keeps_only_grounded_sibling(tmp_path, monkeypatch):
    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch, 2)
    complete(settings, clock, urls)
    runner = model(lambda items, _: _hours_answer(items[:1]))
    report = collect(runner)['reconfirm']
    assert report['reconfirm_confirmed'] == 1
    assert report['reconfirm_failed_by_reason'] == {'parse_error': 1}
    assert len(runner.calls) == 1


def test_published_gap_without_approval_holds_historical_claim(tmp_path, monkeypatch):
    from hanset_active.collect import published_priority

    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch, 2)
    monkeypatch.setattr(published_priority, '_published', lambda *a, **kw: {
        'spa': dict(price_verified=False, sunday_verified=False)})
    (settings.data_dir / 'site_slug_map.json').write_text(json.dumps({
        'spa-0000': {'venue_key': 'spa-0000', 'site_slug': 'spa'}}))
    result = collect(model())
    assert fetched == urls[1:]
    assert result['reconfirm']['reconfirm_attempted'] == 1
    with closing(store.connect(settings.data_dir)) as db:
        assert all(row['binding_current'] for row in store.read_claims(db))


def test_new_gap_fetch_precedes_ordinary_reconfirmation_and_is_reused(tmp_path, monkeypatch):
    from hanset_active.collect import published_priority
    from hanset_active.db import connect
    from tests.active_bot.test_collect_plan import venue
    from tests.active_bot.test_collect_published_priority import register

    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch)
    monkeypatch.setattr(published_priority, '_published', lambda *a, **kw: {
        'both': dict(price_verified=False, sunday_verified=False)})
    with closing(connect(settings.active_dir / 'active.sqlite3')) as db:
        item = venue(db, 3)
        register((settings, clock, db), (item, 'both'))
    pages[item['urls'][0]] = pages[urls[0]]
    result = collect(model())
    assert fetched == item['urls'] + urls
    assert result['reconfirm']['reconfirm_confirmed'] == 1


def test_approved_gap_skips_incomplete_claims_before_url_review(tmp_path, monkeypatch):
    from hanset_active.collect import published_priority

    url = 'https://venue2.example/hours'
    venue = dict(venue_id='v002', venue_key='key002')
    gaps = {('v002', 'key002'): published_priority.Gap(frozenset({'price'}), frozenset({url}))}
    job = dict(venue, url=url, requested_url=url, name='Fixture', dispatchable=True)
    claim = dict(venue, requested_url=url, source_url=url, final_url=url, parent_url=None,
                 authorization_json=None, identity_mode=None, field='hours', started_at=None, claim_id='valid')
    rows = [{**claim, 'claim_id': field, field: value}
            for field in ('requested_url', 'source_url', 'final_url') for value in (None, '')]
    monkeypatch.setattr(store, 'reconfirm_candidates', lambda *_: [*rows, claim])
    review = Mock(wraps=published_priority.allowed)
    monkeypatch.setattr(published_priority, 'allowed', review)
    clock = FakeClock(datetime.fromisoformat('2026-12-22T20:00:00+09:00'))
    with closing(runtime.connect(tmp_path)) as ledger, closing(store.connect(tmp_path/'ig')) as history:
        selected = reconfirm.candidates(history, ledger, Mock(testing=True, scope='default'),
                                        [], [job], set(), clock, set(), gaps)
        assert [row['claim_id'] for row in selected] == ['valid']
    assert {call.args[0]['claim_id'] for call in review.call_args_list} == {'valid'}


@pytest.mark.parametrize('quota', [False, True])
def test_glm_reconfirm_single_completion(tmp_path, monkeypatch, quota):
    settings, clock, collect, urls, _, _ = workset(tmp_path, monkeypatch, 2)
    complete(settings, clock, urls)
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', 'glm')
    monkeypatch.setenv('ZAI_CODING_PLAN_API_KEY', KEY)
    runner = model(lambda items, n: Response(429, b'{"error":{"code":1113}}') if quota else _hours_answer(items))
    result = collect(runner)
    assert result['provider'] == {'glm': 1}
    assert len(runner.calls) == 1 and not runner.probes
    assert result['reconfirm']['reconfirm_confirmed'] == (0 if quota else 2)
    if quota:
        assert result['reconfirm']['stop'] == 'quota'


def official(tmp_path, monkeypatch, *, historical=False):
    from hanset_active.db import connect
    from tests.active_bot.test_collect_targets import eligible
    from tests.active_bot.test_collect_published_priority import register

    if historical:
        settings, clock, _, _, pages, fetched = workset(tmp_path, monkeypatch)
    else:
        settings, _, _, pages, fetched = _fake_workset(tmp_path, monkeypatch, 0)
        clock = FakeClock(datetime.fromisoformat('2026-12-22T20:00:00+09:00'))
    with closing(connect(settings.active_dir / 'active.sqlite3')) as db:
        target = eligible(db, 3)
        register((settings, clock, db), (target, 'unused'))
        if historical:
            other = eligible(db, 4, website='https://venue4.example/hours')
            pages[other['urls'][0]] = '운영시간 06:00-20:00. ' + 'Visitor information. ' * 9
    (settings.data_dir / 'site_slug_map.json').unlink()
    url = target['urls'][0]
    pages[url] = '운영시간 06:00-18:00. ' + 'Visitor information. ' * 9

    def collect(runner):
        return run_web(settings, clock=clock, testing=True, admission=object(), session=runner,
                       qwen_session=Session())

    return settings, clock, collect, url, pages, fetched


def diagnostic(settings, clock):
    from hanset_active.collect.policy_audit import diagnose
    result = diagnose(settings, clock=clock, testing=True)
    assert result['state'] == 'ok' and not result['auto_publish_to_site'], result
    return result


def test_scheduled_approved_missing_evidence_fetches_before_ordinary_jobs(tmp_path, monkeypatch):
    settings, clock, collect, url, _, fetched = official(tmp_path, monkeypatch, historical=True)
    assert diagnostic(settings, clock)['approved_evidence']['missing'] == 1
    runner = model()
    summary = collect(runner)['reconfirm']
    assert fetched[0] == url and len(set(fetched)) == len(fetched) == 3
    assert summary['approved_scheduled'] == summary['approved_fetched'] == 1
    assert summary['cohort_confirmed'] == 1
    assert '06:00-18:00' in runner.items[0][0]['text']
    result = diagnostic(settings, clock)
    assert result['totals']['current_official'] == result['totals']['fact_candidates'] == 1
    assert collect(runner)['reconfirm']['approved_gaps'] == 0
    assert fetched.count(url) == 1


def empty_answer(items, _):
    return _envelope({'items': [{'index': x['index'], 'claims': []} for x in items]})


@pytest.mark.parametrize('status', ['rules_only', 'applied', 'empty_extraction'])
def test_approved_rule_becomes_eligible(tmp_path, monkeypatch, status):
    settings, clock, collect, url, pages, fetched = official(tmp_path, monkeypatch)
    collect(Session(probe=Response(200, b'{"is_available":false}')))
    with closing(runtime.connect(settings.active_dir)) as ledger, ledger:
        ledger.execute('DELETE FROM provider_health')
    assert diagnostic(settings, clock)['rules_backlog'] == {'retry_pending': 1}
    clock.sleep(601)
    if status != 'rules_only':
        if status == 'empty_extraction':
            with monkeypatch.context() as patch:
                patch.setenv('HANSET_COLLECT_RECONFIRM_BATCH_SIZE', '0')
                collect(model(empty_answer))
        else:
            with closing(store.connect(settings.data_dir)) as db, db:
                db.execute('UPDATE receipts SET disposition=?', (status,))
            complete(settings, clock, [url])
        assert diagnostic(settings, clock)['rules_receipt_status'] == {status: 1}
    before = diagnostic(settings, clock)
    assert before['exclusions']['model_confirmation_required'] == 1
    assert before['rules_backlog'] == {'awaiting_model': 1}
    runner = model()
    report = collect(runner)['reconfirm']
    assert report['selected'] == report['reconfirm_confirmed'] == report['cohort_confirmed'] == 1
    assert report['cohort_remaining'] == 0
    after = diagnostic(settings, clock)
    assert not after['exclusions'].get('model_confirmation_required')
    assert after['totals']['claims_eligible'] == after['totals']['current_official'] == 1
    assert collect(runner)['reconfirm']['reconfirm_attempted'] == 0
    assert len(runner.calls) == 1
    with closing(store.connect(settings.data_dir)) as db:
        assert db.execute('SELECT count(*) FROM claim_reconciliations').fetchone()[0] == 1


@pytest.mark.parametrize('status', ['applied', 'empty_extraction'])
@pytest.mark.parametrize('answer', ['success', 'empty', 'rejected'])
def test_scheduled_approved_due_refresh_reextracts_unchanged_receipt(tmp_path, monkeypatch, status, answer):
    settings, clock, collect, url, pages, fetched = official(tmp_path, monkeypatch)
    collect(model() if status == 'applied' else model(empty_answer))
    if status == 'applied':
        clock.sleep(91 * 86400)
    else:
        assert collect(model())['reconfirm']['approved_due'] == 0
        clock.sleep(86401)
    with closing(store.connect(settings.data_dir)) as db:
        original = list(db.execute('SELECT * FROM claims'))
        receipt = db.execute('SELECT * FROM receipts').fetchone()
        assert receipt['disposition'] == status
    complete(settings, clock, [url])

    def respond(items, n):
        if answer == 'success':
            return _hours_answer(items)
        if answer == 'empty':
            return empty_answer(items, n)
        bad = dict(field='hours', value={'hours': '06:00-18:00', 'scope': 'unspecified'}, quote='absent')
        return _envelope({'items': [{'index': 0, 'claims': [bad]}]})

    runner = model(respond)
    report = collect(runner)['reconfirm']
    assert report['approved_refreshed'] == report['approved_fetched'] == 1
    assert diagnostic(settings, clock)['totals']['current_official'] == int(answer == 'success')
    collect(runner)
    assert len(runner.calls) == 1
    with closing(store.connect(settings.data_dir)) as db:
        assert list(db.execute('SELECT * FROM receipts')) == [receipt]
        assert all(row in list(db.execute('SELECT * FROM claims')) for row in original)
        assert len(store.read_claims(db)) == int(bool(original) or answer == 'success')
        assert db.execute('SELECT count(*) FROM verified_observations').fetchone()[0] == int(
            bool(original) and answer == 'success')


def test_uncapped_batches_and_quota_across_phases(tmp_path, monkeypatch):
    settings, clock, collect, urls, pages, fetched = workset(
        tmp_path, monkeypatch, 241, source=lambda _: '운영시간 06:00-18:00. ' + 'Visitor information. ' * 9)
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_RUN_CAP', '1')
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_DAILY_BUDGET', '2')
    limited = model(lambda *_: Response(429, b'{}'))
    assert collect(limited)['reconfirm']['stop'] == 'quota'
    assert len(limited.calls) == 1
    clock.sleep(3601)
    with closing(runtime.connect(settings.active_dir)) as ledger, ledger:
        ledger.execute('DELETE FROM provider_health')
    fetched.clear()
    runner = model()
    report = collect(runner)['reconfirm']
    assert report['reconfirm_confirmed'] == report['cohort_size'] == 241
    assert report['cohort_remaining'] == 0 and report['stop'] == 'empty'
    assert len(fetched) == len(set(fetched)) == 241
    assert max(map(len, runner.items)) <= 6


def test_interruption_commits_and_resumes_after_lease(tmp_path, monkeypatch):
    from hanset_active.db import connect

    settings, clock, collect, urls, _, _ = workset(tmp_path, monkeypatch, 3)
    connect(settings.active_dir / 'active.sqlite3').close()
    complete(settings, clock, urls)
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_BATCH_SIZE', '1')

    def interrupt(items, n):
        if n == 2:
            raise KeyboardInterrupt
        return _hours_answer(items)

    with pytest.raises(KeyboardInterrupt):
        collect(model(interrupt))
    assert diagnostic(settings, clock)['rules_backlog'] == {'reserved': 1, 'awaiting_model': 1}
    clock.sleep(1801)
    assert diagnostic(settings, clock)['rules_backlog'] == {'awaiting_model': 2}
    with closing(store.connect(settings.data_dir)) as db:
        assert db.execute("SELECT count(*) FROM reconfirm_attempts WHERE outcome='reserved'").fetchone()[0] == 1
    assert collect(model())['reconfirm']['cohort_confirmed'] == 2
    with closing(store.connect(settings.data_dir)) as db:
        assert db.execute('SELECT count(*) FROM claim_reconciliations').fetchone()[0] == 3
        assert db.execute("SELECT count(*) FROM reconfirm_attempts WHERE reason='interrupted'").fetchone()[0] == 1


@pytest.mark.parametrize('mode', ['default', 'override', 'both', 'active', 'absent', 'invalid', 'midnight'])
def test_scheduled_and_diagnose_resolve_same_promotion_policy(tmp_path, monkeypatch, mode):
    from hanset_active.collect.policy_audit import diagnose

    settings, clock, collect, url, _, _ = official(tmp_path, monkeypatch)
    default = settings.data_dir / 'promotion_policy.json'
    override = tmp_path / 'override.json'
    monkeypatch.delenv('HANSET_COLLECT_PROMOTION_POLICY', raising=False)
    if mode in ('override', 'both', 'invalid'):
        default.rename(override)
        monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(override))
        if mode == 'both':
            default.write_text('{"schema_version":1,"approvals":[]}')
        if mode == 'invalid':
            override.write_text('{}')
    elif mode == 'absent':
        default.unlink()
    elif mode == 'active':
        default.rename(settings.active_dir / default.name)
    elif mode == 'midnight':
        data = json.loads(default.read_text())
        data['approvals'][0]['approved_at'] = '2026-12-23'
        default.write_text(json.dumps(data))
        assert diagnose(settings, clock=clock, testing=True)['reason'] == 'promotion_policy_invalid'
        clock.sleep(4 * 3600)
    before = diagnose(settings, clock=clock, testing=True)
    result = collect(model())
    summary = result['reconfirm']
    if mode == 'invalid':
        assert result['promotion']['reason'] == before['reason'] == 'promotion_policy_invalid'
        assert summary['approved_scheduled'] == 0
    else:
        expected = int(mode not in ('active', 'absent'))
        assert summary['approved_total'] == before['policy']['approvals'] == expected
        assert summary['approved_gaps'] == before['approved_evidence']['gaps'] == expected
        assert summary['approved_scheduled'] == expected
        assert summary['approved_blocked'] == before['policy']['blocked'] == 0
        assert result['promotion'].get('warning') == before.get('warning')


@pytest.mark.parametrize('mode', ['cooldown', 'quarantined', 'content', 'version', 'blocked', 'removed'])
def test_approved_guarded_recovery(tmp_path, monkeypatch, mode):
    from hanset_active.db import connect
    from hanset_active.collect.web_extraction import page_text

    settings, clock, collect, url, pages, fetched = official(tmp_path, monkeypatch)
    if mode == 'removed':
        with closing(connect(settings.active_dir / 'active.sqlite3')) as db, db:
            db.execute("UPDATE venues SET state='closed'")
    elif mode == 'blocked':
        with closing(store.connect(settings.data_dir)) as db:
            store.remember_web_target_block(db, url, 'blocked', status=403, final_url=url, clock=clock, testing=True)
    else:
        row = dict(requested_url=url, url=url, venue_id='v003', venue_key='key003',
                   content_hash=store.digest(page_text(pages[url])))
        with closing(runtime.connect(settings.active_dir)) as ledger:
            for _ in range(1 if mode == 'cooldown' else 3):
                runtime.retry_web(ledger, row, clock, 'model_grounding_rejected')
        if mode == 'content':
            pages[url] += 'New evidence.'
        if mode == 'version':
            monkeypatch.setattr(runtime, 'extractor_version', lambda: 'updated')
    runner = model()
    result = collect(runner)
    assert fetched == ([] if mode in ('blocked', 'removed') else [url])
    assert len(runner.calls) == int(mode in ('content', 'version'))
    assert result['reconfirm']['approved_blocked'] == int(mode == 'removed')


@pytest.mark.parametrize('mode', ['retired', 'legacy', 'review', 'redirect', 'missing_authorization'])
def test_exact_binding_recovery(tmp_path, monkeypatch, mode):
    from hanset_active.collect.web_grants import WebGrants
    from hanset_active.fetcher import FetchResult

    settings, clock, collect, url, pages, fetched = official(tmp_path, monkeypatch)
    collect(Session(probe=Response(200, b'{"is_available":false}')))
    clock.sleep(601)
    with closing(runtime.connect(settings.active_dir)) as ledger, ledger:
        ledger.execute('DELETE FROM provider_health')
    with closing(store.connect(settings.data_dir)) as db, db:
        if mode == 'retired':
            WebGrants(db, 'default', complete=True, disabled=set(), testing=True).reconcile([])
        else:
            db.execute('UPDATE receipts SET binding_current=0')
            if mode == 'legacy':
                db.execute('UPDATE web_receipt_scopes SET binding_current=0')
            if mode == 'missing_authorization':
                db.execute('UPDATE receipts SET authorization_json=NULL')
    if mode in ('review', 'redirect'):
        with closing(runtime.connect(settings.active_dir)) as ledger:
            runtime.retry_web(ledger, dict(requested_url=url, url=url, venue_id='v003', venue_key='key003'),
                              clock, runtime.BINDING_CHANGED)
    if mode == 'redirect':
        monkeypatch.setattr('hanset_active.collect.service.Fetcher.fetch', lambda *_a, **_kw: FetchResult(
            url + '/other', 'ok', status=200, content=f'<main>{pages[url]}</main>'.encode(), content_type='text/html'))
    state = 'awaiting_model' if mode == 'retired' else (
        'binding_revoked' if mode == 'missing_authorization' else 'binding_restore_pending')
    assert diagnostic(settings, clock)['rules_backlog'] == {state: 1}
    with closing(store.connect(settings.data_dir)) as db:
        assert store.read_claims(db)[0]['binding_current'] == 0
    result = collect(model())
    restored = mode not in ('redirect', 'missing_authorization')
    assert result['reconfirm']['bindings_restored'] == int(restored)
    with closing(store.connect(settings.data_dir)) as db:
        assert store.read_claims(db)[0]['binding_current'] == int(restored)
    if restored:
        collect(model())
    assert diagnostic(settings, clock)['totals']['current_official'] == int(restored)


def test_scheduled_approved_redirect_cannot_qualify(tmp_path, monkeypatch):
    from hanset_active.fetcher import FetchResult

    settings, clock, collect, url, pages, fetched = official(tmp_path, monkeypatch)

    def redirect(_self, requested, **kwargs):
        fetched.append(requested)
        return FetchResult(requested + '/moved', 'ok', status=200, content_type='text/html',
                           content=f'<main>{pages[url]}</main>'.encode())

    monkeypatch.setattr('hanset_active.collect.service.Fetcher.fetch', redirect)
    assert collect(model())['reconfirm']['approved_fetched'] == 1
    assert fetched == [url]
    result = diagnostic(settings, clock)
    assert result['totals']['current_official'] == result['totals']['fact_candidates'] == 0


def test_changed_version_is_extracted_without_confirming_history(tmp_path, monkeypatch):
    from hanset_active.db import connect

    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch)
    connect(settings.active_dir / 'active.sqlite3').close()
    complete(settings, clock, urls)
    pages[urls[0]] += ' Changed information.'
    report = collect(model())['reconfirm']
    assert report['changed_content'] == report['cohort_remaining'] == 1
    assert report['cohort_confirmed'] == 0 and fetched == urls
    assert report['cohort_attribution'] == {'authorization': 0, 'model': 0, 'source': 1,
                                            'publication': 0, 'unknown': 0}
    assert diagnostic(settings, clock)['rules_backlog'] == {'source_changed': 1}
    with closing(store.connect(settings.data_dir)) as db:
        claims = store.read_claims(db)
        assert len({row['content_hash'] for row in claims}) == 2
        assert {row['extraction_method']: row['model_confirmed'] for row in claims} == {'rules': False, 'model': True}


def test_strict_provider_mismatch_holds_model_calls(tmp_path, monkeypatch):
    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch, 2)
    complete(settings, clock, urls)
    monkeypatch.setenv('HANSET_COLLECT_STRICT_PROVIDER', 'glm')  # model_only stays deepseek
    runner = model()
    result = collect(runner)
    assert result['provider_mismatch'] is True
    assert result['reconfirm']['stop'] == 'model_unavailable'
    assert not runner.calls and not runner.probes
    assert result['reconfirm']['cohort_failed_by_reason'] == {'model_unavailable': 2}
    with closing(runtime.connect(settings.active_dir)) as db:
        assert db.execute("SELECT count(*) FROM model_usage WHERE kind='completion'").fetchone()[0] == 0


def test_cohort_accounting_invariants_and_attribution(tmp_path, monkeypatch):
    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch, 3)
    complete(settings, clock, urls)
    runner = model()
    result = collect(runner)
    summary = result['reconfirm']
    assert reconfirm.cohort_valid(summary)
    assert summary['cohort_initial'] == summary['cohort_size'] == 3
    assert summary['cohort_confirmed'] == summary['cohort_confirmed_attempts'] == 3
    assert summary['cohort_remaining'] == 0
    assert summary['cohort_end_unconfirmed'] == 0 and summary['cohort_incoming'] == 0
    assert summary['cohort_attempted'] == 3 and summary['cohort_failed_by_reason'] == {}
    assert summary['cohort_attribution'] == {'authorization': 0, 'model': 0, 'source': 0,
                                             'publication': 3, 'unknown': 0}
    # Same evidence+value replayed after confirmation => no new model work.
    second = collect(runner)
    assert second['reconfirm']['reconfirm_attempted'] == 0
    assert second['reconfirm']['cohort_initial'] == 0 and second['reconfirm']['cohort_attempted'] == 0
    assert len(runner.calls) == 1
    with closing(runtime.connect(settings.active_dir)) as db:
        assert db.execute("SELECT count(*) FROM model_usage WHERE kind='completion'").fetchone()[0] == 1


def test_same_evidence_dedupe_after_confirmed(tmp_path, monkeypatch):
    # A re-collected receipt with identical canonical evidence+value but a new
    # receipt/claim id must be skipped in reconfirm_candidates, not re-billed.
    # Regression: success_key_for received a sqlite3.Row (no .get()) and
    # returned None, so the same-evidence skip never fired.
    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch, 1)
    complete(settings, clock, urls)
    collect(model())
    with closing(store.connect(settings.data_dir)) as db:
        confirmed = store.read_claims(db)[0]
        assert confirmed['model_confirmed']
        receipt = db.execute('SELECT * FROM receipts WHERE receipt_id=?',
                             (confirmed['receipt_id'],)).fetchone()
        claim = db.execute('SELECT * FROM claims WHERE claim_id=?',
                           (confirmed['claim_id'],)).fetchone()
        dup_receipt = dict(receipt)
        dup_receipt['receipt_id'] = 'r-dup'
        dup_receipt['source_url'] = receipt['source_url'] + '#dup'
        dup_receipt['disposition'] = 'rules_only'
        dup_receipt['binding_current'] = 1
        columns = list(dup_receipt)
        db.execute(f"INSERT INTO receipts ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                   tuple(dup_receipt[c] for c in columns))
        db.execute("""INSERT INTO web_receipt_scopes (scope, receipt_id, parent_url, binding_current)
                      SELECT scope, 'r-dup', parent_url, 1 FROM web_receipt_scopes WHERE receipt_id=?""",
                   (confirmed['receipt_id'],))
        dup_claim = dict(claim)
        dup_claim['claim_id'] = 'c-dup'
        dup_claim['receipt_id'] = 'r-dup'
        dup_claim['source_url'] = dup_receipt['source_url']
        dup_claim['extraction_method'] = 'rules'
        columns = list(dup_claim)
        db.execute(f"INSERT INTO claims ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                   tuple(dup_claim[c] for c in columns))
        now = kst_now(clock)
        assert not list(store.reconfirm_candidates(db, 'default', now))  # deduped
        # A corrected value is a different fingerprint and re-verifies.
        with db:
            db.execute("UPDATE claims SET value_json=? WHERE claim_id='c-dup'",
                       (json.dumps({'hours': '09:00-19:00', 'scope': 'unspecified'}),))
        assert [r['claim_id'] for r in store.reconfirm_candidates(db, 'default', now)] == ['c-dup']


def test_cohort_valid_rejects_inconsistent_summary(tmp_path, monkeypatch):
    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch)
    complete(settings, clock, urls)
    summary = collect(model())['reconfirm']
    assert reconfirm.cohort_valid(summary)
    for patch in ({'cohort_initial': summary['cohort_initial'] + 1},
                  {'cohort_confirmed': -1},
                  {'cohort_attempted': summary['cohort_attempted'] + 1},
                  {'cohort_confirmed_attempts': 99},
                  {'cohort_attribution': {'publication': summary['cohort_initial'] - 1}}):
        assert not reconfirm.cohort_valid({**summary, **patch})


def test_cohort_valid_allows_confirm_then_supersede():
    # A claim confirmed this run can be superseded later in the same run
    # (reconfirm runs before bulk extraction), landing in cohort_replaced while
    # its attempt still counts as confirmed. The activity bound is therefore
    # confirmed + replaced, not confirmed alone.
    summary = {
        'cohort_initial': 1,
        'cohort_confirmed': 0, 'cohort_replaced': 1, 'cohort_quarantined': 0,
        'cohort_held': 0, 'cohort_unprocessed': 0, 'cohort_unconfirmed': 0,
        'cohort_remaining': 0, 'cohort_incoming': 0, 'cohort_end_unconfirmed': 0,
        'cohort_attempted': 1, 'cohort_confirmed_attempts': 1, 'cohort_mismatch': 0,
        'cohort_failed_by_reason': {},
        'cohort_attribution': {'authorization': 0, 'model': 0, 'source': 1,
                               'publication': 0, 'unknown': 0},
    }
    assert reconfirm.cohort_valid(summary)
    assert not reconfirm.cohort_valid({**summary, 'cohort_confirmed_attempts': 2})


def test_starved_signal_condition():
    # selected > 0 and zero attempts warn for non-model/config stops only.
    base = {'selected': 3, 'reconfirm_attempted': 0, 'stop': 'empty'}
    assert reconfirm.starved(base)
    assert reconfirm.starved({**base, 'stop': 'active_body_cap'})
    assert reconfirm.starved({**base, 'stop': 'proxy_unavailable'})
    for stop in ('quota', 'model_unavailable', 'model_budget_exhausted',
                 'disabled', 'single_provider_required'):
        assert not reconfirm.starved({**base, 'stop': stop})
    assert not reconfirm.starved({**base, 'selected': 0})
    assert not reconfirm.starved({**base, 'reconfirm_attempted': 1})


def test_unprocessed_attribution_distinguishes_selected():
    # never-attempted, never-selected -> source-text gap.
    assert store._cohort_attribution('unprocessed', None, 1, False, False) == 'source'
    # selected-but-not-reached (awaiting_model) -> model gap.
    assert store._cohort_attribution('unprocessed', None, 1, False, True) == 'model'
    # previously attempted -> model gap.
    assert store._cohort_attribution('unprocessed', None, 1, True, False) == 'model'
    # a revoked binding is authorization regardless of attempt/selection.
    assert store._cohort_attribution('unprocessed', None, 0, False, False) == 'authorization'


def test_reconfirm_attempt_links_model_usage_and_cost_unknown(tmp_path, monkeypatch):
    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch, 2)
    complete(settings, clock, urls)
    collect(model())
    with closing(store.connect(settings.data_dir)) as db:
        attempts = list(db.execute("SELECT * FROM reconfirm_attempts WHERE outcome='confirmed'"))
        assert len(attempts) == 2
        assert all(a['model_attempt_id'] is not None and a['success_key'] for a in attempts)
        assert len({a['success_key'] for a in attempts}) == 2  # distinct evidence+value
    with closing(runtime.connect(settings.active_dir)) as db:
        usage_id = db.execute("SELECT attempt_id FROM model_usage WHERE kind='completion'").fetchone()[0]
        assert db.execute("SELECT cost_amount FROM model_usage WHERE kind='completion'").fetchone()[0] is None
    assert {a['model_attempt_id'] for a in attempts} == {usage_id}


def test_deadline_stop_reports_model_budget_exhausted(tmp_path, monkeypatch):
    # A scheduled run whose soft deadline is already past holds new completions
    # before dispatch and labels the stop model_budget_exhausted (not the
    # generic model_unavailable), while the retryable claim ledger keeps the
    # existing model_unavailable reason.
    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch, 2)
    complete(settings, clock, urls)
    monkeypatch.setattr('hanset_active.collect.service.COLLECT_TIMEOUT_SECONDS', 0)
    monkeypatch.setattr('hanset_active.collect.service.DEADLINE_MARGIN', 0)
    runner = model()
    report = collect(runner)['reconfirm']
    assert report['stop'] == 'model_budget_exhausted'
    assert report['reconfirm_failed_by_reason'] == {'model_unavailable': 2}
    assert not runner.calls
    with closing(runtime.connect(settings.active_dir)) as db:
        assert db.execute("SELECT count(*) FROM model_usage WHERE kind='completion'").fetchone()[0] == 0
