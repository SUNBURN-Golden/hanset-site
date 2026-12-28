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


def test_priority_and_shared_budget(tmp_path, monkeypatch):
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
    assert result['state'] == 'already_complete' and fetched == [urls[2]]
    assert result['reconfirm']['reconfirm_confirmed'] == 1
    assert collect(runner)['reconfirm']['reconfirm_confirmed'] == 1
    assert collect(runner)['reconfirm']['stop'] == 'daily_budget'
    assert len(fetched) == len(runner.calls) == 2
    with closing(store.connect(settings.data_dir)) as db:
        assert {c['receipt_disposition'] for c in store.read_claims(db)} == {'rules_only'}
    clock.sleep(4 * 3600)
    complete(settings, clock, urls)
    assert collect(runner)['reconfirm']['reconfirm_confirmed'] == 1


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
        assert len(store.reserve_reconfirm(db, iter(queue), 'daily', now, 1, 2)) == 1
        assert not store.reserve_reconfirm(second, iter(queue), 'wide', now, 1, 2)
        now += timedelta(hours=1)
        retry = list(store.reconfirm_candidates(second, scope, now))
        attempt, claim = store.reserve_reconfirm(second, iter(retry), 'wide', now, 1, 2)[0]
        with db:
            db.execute('UPDATE web_receipt_scopes SET binding_current=0')
        store.finish_reconfirm(second, attempt, claim, None, now, None)
        assert not store.read_claims(db)[0]['model_confirmed']
        assert store.reconfirm_counts(db, run_id='daily')['reconfirm_failed_by_reason'] == {'interrupted': 1}
        assert store.reconfirm_counts(db, run_id='wide')['reconfirm_failed_by_reason'] == {'source_unavailable': 1}


def test_limits(monkeypatch):
    assert config.reconfirm_limits() == (60, 240, 6)
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_RUN_CAP', '-2')
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_DAILY_BUDGET', 'bad')
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_BATCH_SIZE', '10')
    assert config.reconfirm_limits() == (0, 0, 6)


def test_qualified_mismatch_on_applied_receipt(tmp_path, monkeypatch):
    def source(_):
        return '평일 운영시간 06:00-22:00\n주말 운영시간 06:00-22:00\n타투 입장 불가\n' + 'Visitor information. ' * 8

    settings, clock, collect, urls, pages, fetched = workset(tmp_path, monkeypatch, source=source)
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_RUN_CAP', '0')
    tattoo = {'field': 'tattoo_policy', 'value': 'not_allowed', 'quote': '타투 입장 불가'}
    first = model(lambda *_: _envelope({'items': [{'index': 0, 'claims': [tattoo]}]}))
    assert collect(first)['reconfirm']['stop'] == 'disabled'
    monkeypatch.setenv('HANSET_COLLECT_RECONFIRM_RUN_CAP', '2')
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


def test_scheduled_daily_and_wide_share_allowance(tmp_path, monkeypatch, capsys):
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
    assert json.loads(capsys.readouterr().out)['reconfirm']['reconfirm_confirmed'] == 1
    assert job.collect('wide_collect', kst_now(clock), object())
    assert json.loads(capsys.readouterr().out)['reconfirm']['stop'] == 'daily_budget'
    assert len(fetched) == len(runner.calls) == 1
    job.metrics._capture(day)
    report = job.metrics._report(day, day)
    assert job.metrics._valid_line(report)
    assert report['reconfirm_attempted'] == report['reconfirm_confirmed'] == 1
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
    with closing(runtime.connect(tmp_path)) as ledger:
        selected = reconfirm.candidates(None, ledger, Mock(testing=True), [], [job], set(), clock, set(), gaps)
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
