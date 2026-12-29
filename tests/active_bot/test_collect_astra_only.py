"""Strict Astra routing, synthetic CLI transcripts and in-memory isolation checks."""
from contextlib import closing
from io import BytesIO
import json
from unittest.mock import MagicMock, Mock

import pytest

from hanset_active.collect import (CollectError, codex_exec, codex_profile, config,
                                  deepseek, ground, model_report, ops_health, plan, runtime, scheduled, service)
from hanset_active.collect.deepseek import DeepSeek, Policy
from hanset_active.util.timeutil import FakeClock
from tests.active_bot.test_collect_daily_metrics import capture, job
from tests.active_bot.test_collect_deepseek import _state
from tests.active_bot.test_collect_ingest import _batch, _clock, _settings, _watch
from tests.active_bot.test_collect_plan import env, venue
from tests.active_bot.test_collect_reconfirm import complete, workset
from tests.active_bot.test_collect_retry4 import fake_requests, reply
from tests.active_bot.test_collect_subpages import ROOT, html, setup_run
from tests.active_bot.test_collect_web import _fake_workset, _hours_answer
from tests.active_bot.test_scheduled_collect import Wait, at, export_fixture, ready, sha

MODEL = 'gpt-6.3-astra-xhigh'


@pytest.fixture(autouse=True)
def no_background_recovery(monkeypatch):
    monkeypatch.setattr(codex_exec, 'schedule_recovery', Mock())


@pytest.fixture
def strict(monkeypatch, tmp_path):
    monkeypatch.setenv(deepseek.MODEL_ONLY_ENV, ' Codex ')
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'empty'))
    monkeypatch.setattr(codex_exec, 'CLI', tmp_path / 'missing')
    for key in codex_profile.AUTH_ENV:
        monkeypatch.delenv(key, raising=False)

    def unexpected(*args, **kwargs):
        pytest.fail('unexpected provider or balance probe')

    for name in ('deepseek_key', 'glm_key', 'eligible_qwen_key', '_response'):
        monkeypatch.setattr(deepseek, name, unexpected)
    assert deepseek.model_only() == 'codex'


@pytest.fixture
def calls(strict, monkeypatch):
    calls = []

    def complete(self, state, content, instruction, output, validate, *, astra, channel, split_child):
        assert astra
        calls.append((channel, split_child))
        state.record_provider('codex')
        items = json.loads(content)
        if channel == 'ranking':
            return validate('{"order":[1,0]}')
        if instruction == ground.SUMMARY_INSTRUCTION:
            items = [dict(index=item['index'], text=item['operator_summary']) for item in items]
        return validate(json.loads(_hours_answer(items)._body)['choices'][0]['message']['content'])

    monkeypatch.setattr(codex_exec.CodexExec, 'complete', complete)
    return calls


@pytest.mark.parametrize('fault', ['disabled', 'missing'])
def test_no_alternate_or_unverified_launch(tmp_path, strict, monkeypatch, fault):
    if fault == 'disabled':
        codex_exec.CLI.touch(mode=0o700)
    else:
        monkeypatch.delenv('HANSET_COLLECT_DISABLE_CODEX')
    state = _state(tmp_path)
    assert not deepseek.credentials_present(state.clock)
    with DeepSeek(state, codex=codex_exec.CodexExec(verify=False)) as router:
        for policy in Policy:
            with pytest.raises(CollectError, match='^missing_credentials$'):
                router.ask(['private input'], policy=policy)
            assert router.last_model is None
    assert not state.model_providers
    with closing(runtime.connect(state.active_dir)) as db:
        assert not db.execute('SELECT 1 FROM model_usage').fetchone()


def events(*items):
    return b''.join(json.dumps(item).encode() + b'\n' for item in items)


def success(text):
    return events({'type': 'thread.started'}, {'type': 'turn.started'},
                  {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': text}},
                  {'type': 'turn.completed', 'usage': {'input_tokens': 42, 'output_tokens': 9}})


@pytest.mark.parametrize('override', [
    {'version': b'codex-cli 0.169.1'},
    {'model': 'gpt-6.2-sol'}, {'reasoning': {'effort': 'high'}}, {'tools': [{'type': 'shell'}]},
    {'input': [{'type': 'additional_tools'}]}, {'instructions': 'HANSET_ISOLATION_FIXTURE'}, {},
])
def test_supervised_check_before_receiving_input(tmp_path, monkeypatch, override):
    # Exercise the real handler without opening a port or executing a binary.
    server = MagicMock()
    server.return_value.__enter__.return_value.server_port = 12345
    monkeypatch.setattr(codex_profile, 'ThreadingHTTPServer', server)
    frames = []
    monkeypatch.setattr(codex_exec, '_send', lambda _, frame: frames.append(frame))
    monkeypatch.setattr(codex_exec.os, 'write', Mock())
    request = dict(content='private', instruction='task', at='2026-12-29', chars=11,
                   channel='ranking', split_child=False, estimated_output_tokens=1200)
    read = Mock(side_effect=[request, {'outcome': 'ok'}])
    monkeypatch.setattr(codex_exec, '_receive', read)

    def run(control, command, cwd, env, prompt, timeout):
        if '--version' in command:
            return override.get('version', b'codex-cli 0.177.3'), 0
        assert command[command.index('--model') + 1] == 'gpt-6.3-astra'
        assert command[command.index('--sandbox') + 1] == 'read-only'
        assert {'--ignore-user-config', '--ignore-rules', '--ephemeral', '--strict-config',
                'model_reasoning_effort="xhigh"', 'web_search="disabled"', 'mcp_servers={}',
                'features.hooks=false', 'features.shell_tool=false', 'skills.include_instructions=false',
                'features.skip_host_skill_discovery=true'} <= set(command)
        model, = json.loads((cwd.parent / 'models.json').read_text())['models']
        assert model['slug'] == 'gpt-6.3-astra' and model['shell_type'] == 'disabled'
        assert [level['effort'] for level in model['supported_reasoning_levels']] == ['xhigh']
        if cwd.parent.name == 'check':
            assert not frames and not read.called and prompt == b'Reply with isolation-ok.'
            assert 'openai_base_url="http://127.0.0.1:12345/v1"' in command
            body = json.dumps({'model': 'gpt-6.3-astra', 'reasoning': {'effort': 'xhigh'},
                               'tools': [], 'input': [], **override}).encode()
            sock = Mock()
            sock.makefile.return_value = BytesIO(
                b'POST /v1/responses HTTP/1.1\r\nAuthorization: Bearer synthetic-loopback-auth\r\n'
                + f'Content-Length: {len(body)}\r\nConnection: close\r\n\r\n'.encode() + body)
            server.call_args.args[1](sock, ('127.0.0.1', 0), None)
            return success('isolation-ok'), 0
        assert prompt == b'task\n\nprivate' and timeout == 120
        assert not any('openai_base_url' in arg for arg in command)
        return success('{}'), 0

    monkeypatch.setattr(codex_exec, '_run', run)
    with closing(runtime.connect(tmp_path)) as db:
        def dispatch():
            codex_exec._dispatch(Mock(), None, db, 'fixture', False, codex_exec.ASTRA_SECONDS,
                                 tmp_path, tmp_path / 'absent', {}, 1, codex_profile.ASTRA)

        if override:
            with pytest.raises(CollectError, match='^model_unavailable$'):
                dispatch()
            assert not frames and not read.called
            assert not db.execute('SELECT 1 FROM model_usage').fetchone()
        else:
            dispatch()
            assert frames[0] == {'ready': True}
            assert db.execute('SELECT provider,model,channel,outcome,prompt_tokens FROM model_usage').fetchall() == [
                ('codex', MODEL, 'ranking', 'ok', 42)]
            runtime.export_usage(tmp_path, db)
            assert json.loads((tmp_path / 'costs/usage.jsonl').read_text())['model'] == MODEL


@pytest.mark.parametrize('message,reason', [
    ('You’ve hit your usage limit. Try again later.', 'model_insufficient_balance'),
    ('insufficient_quota', 'model_insufficient_balance'),
    ('usage_limit_reached', 'model_insufficient_balance'),
    ('429 Too Many Requests', 'model_rate_limited'),
    ('exceeded retry limit, last status: 429 Too Many Requests', 'model_rate_limited'),
    ('rate_limit_exceeded', 'model_rate_limited'),
    ('model rerouted: astra -> other', 'model_transport'),
])
def test_cli_errors(message, reason):
    for error in ({'type': 'error', 'message': message},
                  {'type': 'item.completed', 'item': {'type': 'error', 'message': message}},
                  {'type': 'turn.failed', 'error': {'message': message}}):
        assert codex_exec.decode_events(events(error), 1, astra=True) == (None, {}, reason)
    assert codex_exec.decode_events(success(message), astra=True)[0] == message
    assert codex_exec.decode_events(success('{}'), None, astra=True)[2] == 'model_timeout'


def test_cli_terminal_rate_limit_and_notices():
    message = 'exceeded retry limit, last status: 429 Too Many Requests'
    data = events({'type': 'thread.started'}, {'type': 'turn.started'},
                  {'type': 'error', 'message': message}, {'type': 'turn.failed', 'error': {'message': message}})
    assert codex_exec.decode_events(data, 1, astra=True) == (None, {}, 'model_rate_limited')
    assert codex_exec.decode_events(data, 1)[2] == 'model_transport'
    for message, reason in [('update available', None), ('model rerouted: astra -> other', 'model_transport'),
                            ('reasoning effort reduced to high', 'model_transport'),
                            ('usage limit reached', 'model_insufficient_balance')]:
        notice = events({'type': 'item.completed', 'item': {'type': 'error', 'message': message}})
        text, _, actual = codex_exec.decode_events(notice + success('{}'), astra=True)
        assert actual == reason and text == ('{}' if reason is None else None)


@pytest.mark.parametrize('reason', ['model_rate_limited', 'model_insufficient_balance', 'model_timeout'])
def test_failure_stops_across_policies_and_reconfirm(strict, tmp_path, monkeypatch, reason):
    state = _state(tmp_path)
    send = Mock(side_effect=CollectError(reason))
    monkeypatch.setattr(codex_exec.CodexExec, 'complete', send)
    with DeepSeek(state) as router:
        router.scheduled = True
        for policy, provider in ((Policy.RANKING, None), (Policy.EXTRACTION, 'codex'), (Policy.EXTRACTION, None)):
            with pytest.raises(CollectError, match='^' + reason + '$'):
                router.ask(['data'], policy=policy, reconfirm_provider=provider)
        assert router.quota == ({} if reason == 'model_timeout' else {'codex': reason})
        assert send.call_count == 1
    if reason != 'model_timeout':
        with DeepSeek(state) as router, pytest.raises(CollectError, match='^' + reason + '$'):
            router.ask(['more'], policy=Policy.EXTRACTION)
        assert send.call_count == 1
        state.clock.sleep(6 * 3600)
        with DeepSeek(state) as router, pytest.raises(CollectError):
            router.ask(['more'], policy=Policy.EXTRACTION)
        assert send.call_count == 2


def test_ranking_plan_cache_and_shared_budget(env, calls, monkeypatch):
    settings, clock, db = env
    state = _state(settings.data_dir.parent, clock)
    targets = [venue(db, i) for i in range(2)]
    monkeypatch.setattr(deepseek, 'ASTRA_MAX_CALLS', 1)
    with DeepSeek(state) as router:
        def rank():
            return plan.ensure_daily_plan(settings, state, targets, 'ok', clock=clock, router=router)
        ranked = rank()
        assert ranked['ranking']['model'] == MODEL and MODEL in config.ALLOWED_MODELS
        assert plan.validate_plan(ranked, ranked['day'])
        (settings.data_dir / 'plans' / (ranked['day'] + '.json')).unlink()
        assert rank()['ranking']['reason'] == 'decision_cached'
        with pytest.raises(CollectError, match='model_budget_exhausted'):
            router.ask(['x'], policy=Policy.EXTRACTION)
        assert not router.quota
    assert calls == [('ranking', False)]


def test_summary_cli_only(tmp_path, monkeypatch, calls):
    settings = _settings(tmp_path)
    _watch(settings)
    path = _batch(settings)
    monkeypatch.setattr(codex_exec, 'available', lambda: True)
    result = service.run_ingest(settings, clock=_clock())
    assert result['success'] and not path.exists()
    assert result['provider'] == {'codex': 1} and calls == [('extraction', False)]


@pytest.mark.parametrize('during_fetch', [False, True])
def test_reconfirm_budget_leaves_no_leases(tmp_path, monkeypatch, request, during_fetch):
    monkeypatch.setenv(deepseek.MODEL_ONLY_ENV, 'deepseek')
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'fixture')
    settings, clock, collect, urls, _, fetched = workset(tmp_path, monkeypatch, 3)
    complete(settings, clock, urls)
    calls = request.getfixturevalue('calls')
    with monkeypatch.context() as patch:
        if during_fetch:
            fetch = service.Fetcher.fetch

            def slow(*args, **kwargs):
                clock.sleep(deepseek.ASTRA_DISPATCH_SECONDS)
                return fetch(*args, **kwargs)

            patch.setattr(service.Fetcher, 'fetch', slow)
        else:
            patch.setattr(deepseek, 'ASTRA_MAX_CALLS', 1)
            patch.setenv('HANSET_COLLECT_RECONFIRM_BATCH_SIZE', '1')
        report = collect(None)['reconfirm']
    assert report['stop'] == 'model_budget_exhausted'
    confirmed = 0 if during_fetch else 1
    assert len(fetched) == 1 and report['reserved'] == 0
    assert report['reconfirm_confirmed'] == len(calls) == confirmed
    assert collect(None)['reconfirm']['reconfirm_confirmed'] == 3 - confirmed


def test_web_stops_fetching_and_resumes(tmp_path, monkeypatch, calls):
    settings, _, urls, _, fetched = _fake_workset(tmp_path, monkeypatch, 8)
    monkeypatch.setattr(deepseek, 'ASTRA_MAX_CALLS', 1)
    clock = FakeClock()
    first = service.run_web(settings, clock=clock, testing=True, admission=object())
    assert first['state'] == 'partial' and first['reason'] == 'model_budget_exhausted'
    assert len(fetched) == first['counts']['committed'] == 6
    second = service.run_web(settings, clock=clock, testing=True, admission=object())
    assert second['success'] and second['counts']['committed'] == 2
    assert sorted(fetched) == urls and len(calls) == 2


def test_oversized_page_spends_no_calls_and_next_url_completes(tmp_path, monkeypatch, calls):
    settings, path, urls, pages, fetched = _fake_workset(tmp_path, monkeypatch, 2, distinct=False)
    clock = FakeClock()
    # Five full fragments fit per batch by encoded size, despite the six-item limit.
    fragment = 'info ' * 800
    pages[urls[0]] = fragment * 31
    result = service.run_web(settings, clock=clock, testing=True, targets_path=path)
    assert fetched == urls and result['reason'] == 'model_input_limit'
    assert result['counts']['committed'] == result['counts']['pending'] == len(calls) == 1
    with closing(runtime.connect(settings.active_dir)) as db:
        assert db.execute('SELECT requested_url,reason FROM extraction_retries').fetchall() == [
            (urls[0], 'model_input_limit')]
        assert db.execute('SELECT requested_url FROM web_completions').fetchall() == [(urls[1],)]

    pages[urls[0]] = fragment * 30
    retry = service.run_web(settings, clock=clock, testing=True, targets_path=path)
    assert retry['success'] and fetched == urls + [urls[0]] and len(calls) == 7


def test_crawl_delay_defers_body_until_a_run_can_wait_in_full(tmp_path, monkeypatch, calls):
    settings, path = setup_run(tmp_path, monkeypatch)
    clock = FakeClock()
    fetch = service.Fetcher.fetch
    elapsed = deepseek.ASTRA_DISPATCH_SECONDS - 1

    def late_fetch(*args, **kwargs):
        clock.sleep(elapsed)
        return fetch(*args, **kwargs)

    monkeypatch.setattr('hanset_active.fetcher.is_korean_news', lambda url: True)
    requests = fake_requests(monkeypatch, settings.active_dir, {
        ROOT + '/robots.txt': reply(body=b'User-agent: *\nCrawl-delay: 600\n'),
        ROOT: reply(body=html()),
    }.__getitem__)
    with monkeypatch.context() as patch:
        patch.setattr(service.Fetcher, 'fetch', late_fetch)
        result = service.run_web(settings, clock=clock, testing=True, targets_path=path)
    assert result['state'] == 'partial' and result['reason'] == 'active_body_cap'
    assert requests == [ROOT + '/robots.txt'] and clock.elapsed == elapsed and not calls
    retry = service.run_web(settings, clock=clock, testing=True, targets_path=path)
    assert retry['success'] and len(calls) == 1
    assert requests == [ROOT + '/robots.txt', ROOT] and clock.elapsed == elapsed + 600


def test_elapsed_budget_defers_buffered_pages(tmp_path, monkeypatch, calls):
    settings, path, urls, _, _ = _fake_workset(tmp_path, monkeypatch, 2)
    clock = FakeClock()
    fetch = service.Fetcher.fetch

    def slow(*args, **kwargs):
        clock.sleep(deepseek.ASTRA_DISPATCH_SECONDS)
        return fetch(*args, **kwargs)

    monkeypatch.setattr(service.Fetcher, 'fetch', slow)
    result = service.run_web(settings, clock=clock, testing=True, targets_path=path)
    assert result['reason'] == 'model_budget_exhausted' and not calls
    assert result['counts']['rules_fallback'] == 1
    assert model_report.retries(settings, clock)['reasons'] == {'model_budget_exhausted': 1}
    with closing(runtime.connect(settings.active_dir)) as db:
        assert db.execute('SELECT requested_url,reason FROM extraction_retries').fetchall() == [
            (urls[0], 'model_budget_exhausted')]
        assert not db.execute('SELECT 1 FROM web_completions').fetchone()


def test_expired_budget_skips_search(tmp_path, strict):
    state = _state(tmp_path)
    with DeepSeek(state) as router:
        state.clock.sleep(deepseek.ASTRA_DISPATCH_SECONDS)
        assert router.dispatch_stop('transport_retry_pending') == 'transport_retry_pending'
        outcome = service._default_search(state.active_dir, router)()
        assert outcome.status == 'skipped' and outcome.reason == 'tavily_skipped'


@pytest.mark.parametrize('reason,changes', [
    ('model_budget_exhausted', 'ok'), ('model_budget_exhausted', 'detector_error'),
    ('model_rate_limited', 'ok'), ('model_timeout', 'ok'),
])
def test_partial_wide_slot_spends_attempt_without_publication(job, monkeypatch, strict, reason, changes):
    ready(job, monkeypatch)
    job.clock.start = at('20T11:30')
    job.write_stamp('active', 'ok', at('20T10:40'))
    job.write_stamp('daily_collect', 'ok', at('20T04:30'))
    result = dict(state='partial', reason=reason, success=False, changes=dict(reason=changes))
    if changes == 'ok':
        result['changes']['export'] = export_fixture(job.settings, [sha(b'change')])
    monkeypatch.setattr(scheduled, 'run_web', Mock(return_value=result))
    monkeypatch.setattr(job, 'start_payload', lambda name, slot, fds:
                        Wait(lambda: int(not job.collect(name, slot, None))))
    assert job.run_job('wide_collect')[0] == 1
    assert not job.eligible(('wide_collect',))
    assert job.run_job('wide_collect') == (0, 'slot_complete')
    assert scheduled.run_web.call_count == 1
    assert not (job.stamps / 'wide_collect.ok').exists()
    assert not job.checkpoint.exists()
    assert not list(job.outbox.requests.glob('*.json'))


def test_health_and_historical_daily_metrics(job, strict):
    with closing(runtime.connect(job.settings.active_dir)) as db:
        for model, outcome in [('sol62-high', 'ok'), (MODEL, 'model_rate_limited')]:
            attempt = runtime.dispatched(db, 'codex', model, 'completion', job.clock, 10)
            runtime.finished(db, attempt, outcome)
        runtime.remember_health(db, 'codex', job.clock, 'rate_limited')
    report = ops_health._database('runtime', job.metrics.model_path, job.clock)
    assert report['codex'] == 'held' and report['latest_100'] == {'model_rate_limited': 1}
    row = capture(job)
    assert row['provider_calls']['codex'] == 2
    assert row['model_usage'] == {'deepseek_calls': 0, 'quota_stops': 1}
