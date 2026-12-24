"""Isolated DeepSeek-only completion, evidence, retry and reporting fixtures."""
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
import json
import sqlite3

import pytest

from hanset_active.collect import ModelInvalid, deepseek, ground, model_report, runtime, service
from hanset_active.collect.diagnostic_db import ledger
from hanset_active.collect.plan import DeepSeekRanker
from hanset_active.util.timeutil import FakeClock, kst_now
from tests.active_bot.test_collect_deepseek import KEY, Response, Session, _envelope, _state, healthy
from tests.active_bot.test_collect_web import WebModel, _fake_workset, _hours_answer, _settings


@pytest.fixture(autouse=True)
def only(monkeypatch):
    monkeypatch.delenv('HANSET_COLLECT_MODEL_ONLY', raising=False)
    monkeypatch.setenv('DEEPSEEK_API_KEY', KEY)
    monkeypatch.setattr(deepseek, 'eligible_qwen_key', lambda _: pytest.fail('other provider'))
    monkeypatch.setattr(deepseek.codex_exec.CodexExec, 'complete', lambda *a: pytest.fail('other provider'))
    # Finish recovery before offline reports check the ledger and its WAL sidecars.
    monkeypatch.setattr(service.codex_exec, 'schedule_recovery', service.codex_exec.recover)


def envelope(content, stop='stop'):
    return {'choices': [{'message': {'content': content}, 'finish_reason': stop}],
            'usage': {'prompt_tokens': 11, 'completion_tokens': 5}}


@pytest.mark.parametrize('answer,reason', [
    (None, 'response_envelope'), ({'choices': []}, 'response_envelope'),
    (envelope('{"x":2}', 'length'), 'finish_reason'),
    (envelope('```json\n{"x":1}\n``` stray'), 'fence'),
    (envelope('```JSON\n{}\n```'), 'fence'), (envelope('```\n{}\n```'), 'fence'),
    (envelope('```json\n{}\n```\n```json\n{}\n```'), 'fence'),
    (envelope('```json\n{"x":1,"x":2}\n```'), 'duplicate_key'),
    (envelope('{"x":NaN}'), 'json_parse'), (envelope('[]'), 'batch_schema'),
    (envelope('stray\n```json\n{}\n```'), 'json_parse'),
])
def test_bad_envelopes(answer, reason):
    with pytest.raises(ModelInvalid, match='^model_invalid$') as err:
        deepseek._completion_json(answer, 'deepseek')
    assert err.value.detail == reason


@pytest.mark.parametrize('claim,reason', [
    ({'field': 'extra', 'value': True, 'quote': 'a'}, 'claim_schema'),
    ({'field': 'hours', 'value': 3, 'quote': 'a'}, 'claim_value'),
    ({'field': 'parking', 'value': True, 'quote': 'x'*241}, 'quote_length'),
])
def test_fenced_batch_never_commits_bad_document(tmp_path, monkeypatch, claim, reason):
    settings, path, urls, _, _ = _fake_workset(tmp_path, monkeypatch, 6)

    def respond(items, _):
        answer = json.loads(json.loads(_hours_answer(items)._body)['choices'][0]['message']['content'])
        answer['items'][1]['claims'].append(claim)
        content = '  ```json\r\n' + json.dumps(answer) + '\r\n```\n'
        return Response(200, json.dumps(envelope(content)).encode())

    model = WebModel(respond)
    model.probe = healthy()
    result = service.run_web(settings, targets_path=path, clock=FakeClock(), session=model, testing=True)
    assert result['counts']['committed'] == 5 and result['counts']['pending'] == 1
    assert len(model.calls) == 1
    with ledger(settings.data_dir / 'collector.sqlite3') as db:
        assert {row[0] for row in db.execute('SELECT source_url FROM claims')} == set(urls) - {urls[4]}
        assert not db.execute('SELECT 1 FROM fact_candidates').fetchone()
    report = model_report.usage(settings)
    assert report['invalid_reasons'] == {reason: 1}
    assert report['tokens_per_new_model_claim'] == 3.2
    assert report['totals']['fence_recovered'] == report['totals']['isolated_items'] == 1
    assert report['new_model_claims'] == 5 and report['channels'] == {'extraction': 1}
    assert not report['split_outcomes'] and KEY not in json.dumps(report)


def test_extra_wrapper_key_rejects_even_grounded_items(tmp_path, monkeypatch):
    settings, path, _, _, _ = _fake_workset(tmp_path, monkeypatch, 1)

    def respond(items, _):
        answer = json.loads(json.loads(_hours_answer(items)._body)['choices'][0]['message']['content'])
        return _envelope(dict(answer, extra='fixture-only'))

    model = WebModel(respond)
    model.probe = healthy()
    result = service.run_web(settings, targets_path=path, clock=FakeClock(), session=model, testing=True)
    assert result['reason'] == 'model_invalid' and len(model.calls) == 1
    report = model_report.usage(settings)
    assert report['invalid_reasons'] == {'batch_schema': 1}
    assert report['outcomes']['model_invalid'] == 1
    assert 'fixture-only' not in json.dumps(report)
    with ledger(settings.data_dir / 'collector.sqlite3') as db:
        assert not db.execute('SELECT 1 FROM receipts').fetchone()
        assert not db.execute('SELECT 1 FROM claims').fetchone()


def test_metrics_conserve_invalid_calls_and_count_split_children(tmp_path, monkeypatch):
    settings, path, _, _, _ = _fake_workset(tmp_path, monkeypatch, 4)
    clock = FakeClock()

    def respond(items, attempt):
        if attempt == 1:
            return _envelope({'items': [{'index': 0, 'claims': []}] * len(items)})
        if attempt == 2:
            return _hours_answer(items)
        return _envelope({'items': []})

    model = WebModel(respond)
    model.probe = healthy()
    service.run_web(settings, targets_path=path, clock=clock, session=model, testing=True)
    assert [len(items) for items in model.items] == [4, 2, 2]
    state = _state(tmp_path, clock)
    with deepseek.DeepSeek(state, session=Session(_envelope({'order': [9]}))) as router:
        ranker = DeepSeekRanker(state, model=settings.model, router=router)
        assert ranker.rank([dict(gap_count=1, fields=[], channels=[])])[1] == 'fallback_model_invalid'
    with deepseek.DeepSeek(state, session=Session(Response(400, b'not-json'))) as router:
        with pytest.raises(ModelInvalid):
            router.ask([{}], policy=deepseek.Policy.RANKING)
    report = model_report.usage(settings, kst_now(clock).date().isoformat())
    assert report['invalid_reasons'] == dict(index_duplicate=1, index_missing=1,
                                             ranking_permutation=1, http_bad_request=1)
    assert sum(report['invalid_reasons'].values()) == report['outcomes']['model_invalid']
    assert report['split_outcomes'] == {'ok': 1, 'model_invalid': 1}
    assert report['channels'] == {'ranking': 2, 'extraction': 3}
    assert report['totals']['probes'] == 1


@pytest.mark.parametrize('reason,hours', [('model_invalid', (2, 12, 48)),
                                          ('model_grounding_rejected', (12, 48))])
def test_same_page_backoff_survives_restarts_until_content_changes(tmp_path, monkeypatch, reason, hours):
    settings, path, urls, pages, _ = _fake_workset(tmp_path, monkeypatch, 1)
    clock, url = FakeClock(), urls[0]

    def respond(items, _):
        if 'changed' in items[0]['text']:
            return _hours_answer(items)
        if reason == 'model_invalid':
            return _envelope({'items': []})
        return _envelope({'items': [{'index': 0, 'claims': [
            {'field': 'showers', 'value': True, 'quote': 'not present'}]}]})

    model = WebModel(respond)
    model.probe = healthy()

    def run():
        return service.run_web(settings, targets_path=path, clock=clock, session=model, testing=True)

    start = kst_now(clock).isoformat()
    for attempt, wait in enumerate(hours, 1):
        assert run()['reason'] == reason
        with ledger(settings.active_dir / 'collect-runtime.sqlite3') as db:
            row = db.execute('SELECT * FROM extraction_retries').fetchone()
            assert row['failures'] == attempt and row['first_failed_at'] == start
            assert row['last_failed_at'] == kst_now(clock).isoformat()
            assert row['retry_at'] == (kst_now(clock) + timedelta(hours=wait)).isoformat()
        clock.sleep(wait * 3600 - 1)
        assert run()['counts']['cooldown'] == 1 and len(model.calls) == attempt
        clock.sleep(1)
    assert run()['reason'] == reason
    clock.sleep(10 * 86400)
    assert run()['counts']['quarantined'] == 1 and len(model.calls) == len(hours) + 1
    with ledger(settings.data_dir / 'collector.sqlite3') as db:
        assert not db.execute('SELECT 1 FROM receipts').fetchone()
    pages[url] += ' changed'
    assert run()['collected'] and len(model.calls) == len(hours) + 2
    with ledger(settings.active_dir / 'collect-runtime.sqlite3') as db:
        assert not db.execute('SELECT 1 FROM extraction_retries').fetchone()


def test_legacy_ledger_pending_markers_and_alternating_errors(tmp_path, monkeypatch):
    clock = FakeClock()
    row = dict(requested_url='https://fixture.test', url='https://fixture.test',
               venue_id='a', venue_key='v', content_hash='a'*64)
    with closing(sqlite3.connect(tmp_path / 'collect-runtime.sqlite3')) as db:
        db.executescript(runtime._SCHEMA)
    with closing(runtime.connect(tmp_path)) as db:
        for reason in ('model_invalid', 'model_grounding_rejected', 'model_invalid', 'model_invalid'):
            runtime.retry_web(db, row, clock, 'pending_fetch')
            runtime.retry_web(db, row, clock, 'pending_extraction')
            runtime.retry_web(db, row, clock, reason)
            clock.sleep(48 * 3600)
        assert runtime.retry_hold(db, row, clock) == 'quarantined'
        monkeypatch.setattr(runtime, 'extractor_version', lambda: 'updated')
        assert not runtime.retry_hold(db, row, clock)
        runtime.retry_web(db, row, clock, 'source_binding_changed')
        runtime.complete_web(db, '2026-01-01', row['url'], 'applied', venue=('other', 'v'))
        runtime.complete_web(db, '2026-01-01', row['url'], 'blocked')
        assert runtime.retry_hold(db, dict(row, content_hash='b'*64), clock) == 'review'


@pytest.mark.parametrize('suffix', ['', '/'], ids=['add-slash', 'remove-slash'])
@pytest.mark.parametrize('changed_final', [
    'https://spa-0.example.test/other',
    'https://other.example.test/visit',
    'https://spa-0.example.test/visit?branch=other',
], ids=['path', 'host', 'query'])
def test_final_url_slash_preserves_only_the_original_binding(tmp_path, monkeypatch, changed_final, suffix):
    settings, path, (canonical,), pages, fetched = _fake_workset(tmp_path, monkeypatch, 1)
    requested = canonical + suffix
    if suffix:
        targets = json.loads(path.read_text())
        targets['targets'][0]['official_urls'] = [requested]
        path.write_text(json.dumps(targets))
        pages[requested] = pages.pop(canonical)
    clock = FakeClock()
    model = WebModel(lambda items, _: _hours_answer(items))
    model.probe = healthy()
    fetch = service.Fetcher.fetch

    def visit(final):
        def redirect(self, url, **kwargs):
            assert kwargs['url_allowed'](final)
            return replace(fetch(self, url, **kwargs), url=final)

        monkeypatch.setattr(service.Fetcher, 'fetch', redirect)
        fetched.clear()
        result = service.run_web(settings, targets_path=path, clock=clock, session=model, testing=True)
        assert fetched == [requested]
        assert len(model.calls) == len(model.probes) == 1
        clock.sleep(86400)
        return result['counts']

    assert visit(requested)['committed'] == 1
    opposite = canonical if suffix else canonical + '/'
    for final in (opposite, requested):
        assert visit(final)['unchanged'] == 1
        with ledger(settings.data_dir / 'collector.sqlite3') as db:
            receipt, = db.execute('SELECT requested_url,final_url,binding_current,authorization_json FROM receipts')
            assert receipt[:3] == (canonical, canonical, 1)
            assert json.loads(receipt['authorization_json'])['final_url'] == canonical
            assert db.execute('SELECT COUNT(*) FROM claims').fetchone()[0] == 1
        with ledger(settings.active_dir / 'collect-runtime.sqlite3') as db:
            assert not db.execute('SELECT 1 FROM extraction_retries').fetchone()

    assert visit(changed_final)['binding_review'] == 1
    pages[requested] += ' changed'
    assert visit(changed_final)['binding_review'] == 1
    with ledger(settings.data_dir / 'collector.sqlite3') as db:
        receipt, = db.execute('SELECT final_url,binding_current FROM receipts')
        assert tuple(receipt) == (canonical, 0)
        assert db.execute('SELECT COUNT(*) FROM claims').fetchone()[0] == 1
        assert not db.execute('SELECT 1 FROM fact_candidates').fetchone()
    with ledger(settings.active_dir / 'collect-runtime.sqlite3') as db:
        retry, = db.execute('SELECT reason,retry_state FROM extraction_retries')
        assert tuple(retry) == ('source_binding_changed', 'review')


def test_rules_binding_review_is_sticky_until_original_grant_returns(tmp_path, monkeypatch):
    settings, path, urls, pages, _ = _fake_workset(tmp_path, monkeypatch, 1)
    clock = FakeClock()
    failed = Session(Response(402, b'{}'), probe=healthy())
    result = service.run_web(settings, targets_path=path, clock=clock, session=failed, testing=True)
    assert result['counts']['rules_fallback'] == 1
    model = WebModel(lambda items, _: _hours_answer(items))
    model.probe = healthy()
    clock.sleep(6 * 3600)
    original = path.read_text()
    changed = json.loads(original)
    changed['targets'][0]['official_domains'] = ['example.test', 'other.test']
    path.write_text(json.dumps(changed))
    for _ in range(2):
        result = service.run_web(settings, targets_path=path, clock=clock, session=model, testing=True)
        assert result['counts']['binding_review'] == 1
        assert not model.calls and not model.probes
        pages[urls[0]] += ' changed'
    with ledger(settings.data_dir / 'collector.sqlite3') as db:
        assert db.execute('SELECT binding_current FROM receipts').fetchone()[0] == 0
    restored = json.loads(original)
    restored['targets'][0]['official_urls'][0] += '/'
    pages[urls[0] + '/'] = pages[urls[0]]
    path.write_text(json.dumps(restored))
    result = service.run_web(settings, targets_path=path, clock=clock, session=model, testing=True)
    assert len(model.calls) == 1 and len(model.probes) == 1 and result['collected']


def test_offline_reports_do_not_open_keys_and_redact_legacy_reasons(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    with closing(runtime.connect(settings.active_dir)) as db:
        with db:
            db.execute("""INSERT INTO model_usage
                (provider,kind,outcome,model,input_chars,max_output_tokens,dispatched_at,invalid_reason)
                VALUES ('deepseek','completion','model_invalid','fixture',0,0,'2026-01-01','private')""")
        runtime.retry_web(db, dict(requested_url='https://private.test', url='https://private.test',
                                   venue_id='v', venue_key='v'), FakeClock(), 'private')
    before = {p: p.stat().st_mtime_ns for p in settings.active_dir.iterdir()}
    monkeypatch.setattr(ground, 'qwen_key', lambda: pytest.fail('credential file'))
    monkeypatch.setattr(ground, '_datago_key', lambda *_: pytest.fail('credential file'))
    with ground.offline_diagnostics():
        report = model_report.usage(settings)
        retries = model_report.retries(settings)
    assert report['invalid_reasons'] == {'unknown': 1}
    assert retries['actions'] == {'unknown': 1} and not retries['inventory_available']
    assert 'private' not in json.dumps([report, retries])
    assert before == {p: p.stat().st_mtime_ns for p in settings.active_dir.iterdir()}


@pytest.mark.parametrize('value', ['deepsekk', '   ', 'all', 'other'])
def test_unrecognized_model_mode_never_enables_fallback(monkeypatch, value):
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', value)
    assert deepseek.model_only() == 'deepseek'


@pytest.mark.parametrize('new_content', [True, False])
def test_default_rebinding_across_venues_always_requires_review(tmp_path, monkeypatch, new_content):
    settings, path, urls, pages, _ = _fake_workset(tmp_path, monkeypatch, 1)
    clock = FakeClock()
    model = WebModel(lambda items, _: _hours_answer(items))
    model.probe = healthy()

    def run():
        return service.run_web(settings, targets_path=path, clock=clock, session=model, testing=True)

    assert run()['collected']
    changed = json.loads(path.read_text())
    changed['targets'][0].update(venue_id='v2', venue_key='v2')
    path.write_text(json.dumps(changed))
    if new_content:
        pages[urls[0]] += ' changed'
    for _ in range(2):
        clock.sleep(86400)
        assert run()['counts']['binding_review'] == 1
    assert len(model.calls) == len(model.probes) == 1
    with ledger(settings.data_dir / 'collector.sqlite3') as db:
        assert not db.execute('SELECT 1 FROM receipts WHERE binding_current=1').fetchone()
    with ledger(settings.active_dir / 'collect-runtime.sqlite3') as db:
        assert db.execute('SELECT retry_state FROM extraction_retries').fetchone()[0] == 'review'


def test_outage_does_not_reset_failure_streak(tmp_path):
    row = dict(requested_url='https://fixture.test', url='https://fixture.test',
               venue_id='a', venue_key='v', content_hash='a'*64)
    clock = FakeClock()
    with closing(runtime.connect(tmp_path)) as db:
        runtime.retry_web(db, row, clock, 'model_invalid')
        clock.sleep(7200)
        runtime.retry_web(db, row, clock, 'model_timeout')
        runtime.retry_web(db, row, clock, 'model_invalid')
        assert db.execute('SELECT failures FROM extraction_retries').fetchone()[0] == 2


def test_retry_review_ids_join_inventory_without_emitting_private_keys(tmp_path, monkeypatch):
    from hanset_active.collect.plan import digest, identity
    settings = _settings(tmp_path)
    row = dict(requested_url='https://private.test', url='https://private.test',
               venue_id='private_id', venue_key='private_key')
    with closing(runtime.connect(settings.active_dir)) as db:
        runtime.retry_web(db, row, FakeClock(), runtime.BINDING_CHANGED)
    monkeypatch.setattr(model_report, '_jobs', lambda *_: {})
    assert 'review' not in model_report.retries(settings)
    report = model_report.retries(settings, review_ids=True)
    entry, = report['review']
    assert entry['target'] == digest(identity(row))
    assert entry['action'] == 'binding_review'
    assert len(entry['retry']) == 64
    assert 'private' not in json.dumps(report)
