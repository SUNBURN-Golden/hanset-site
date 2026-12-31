"""Strict Z.ai routing with synthetic credentials and offline HTTP responses."""
from contextlib import closing
import json

import pytest
import requests

from hanset_active.collect import CollectError, deepseek, ground, runtime
from tests.active_bot.test_collect_deepseek import KEY, QWEN_KEY, Response, Session, _envelope, _state


@pytest.mark.parametrize('raw,expected', [
    (' GLM ', 'glm'), ('Qwen', 'qwen'), ('', ''), (' ', 'deepseek'), ('unknown', 'deepseek'),
])
def test_selection(monkeypatch, raw, expected):
    monkeypatch.setenv(deepseek.MODEL_ONLY_ENV, raw)
    assert deepseek.model_only() == expected


@pytest.fixture
def glm(tmp_path, monkeypatch):
    monkeypatch.setenv(deepseek.MODEL_ONLY_ENV, ' GLM ')
    monkeypatch.setenv('ZAI_CODING_PLAN_API_KEY', f'  {KEY}  ')
    monkeypatch.setenv('ZAI_API_KEY', QWEN_KEY)

    def unexpected(*args, **kwargs):
        pytest.fail('unexpected alternate provider or balance probe')

    for name in ('deepseek_key', 'eligible_qwen_key'):
        monkeypatch.setattr(deepseek, name, unexpected)
    for name in ('_probe', '_deepseek_hold', '_ask_qwen', '_rank', '_extract'):
        monkeypatch.setattr(deepseek.DeepSeek, name, unexpected)
    monkeypatch.setattr(deepseek.codex_exec.CodexExec, 'complete', unexpected)
    return _state(tmp_path)


@pytest.mark.parametrize('policy', list(deepseek.Policy))
@pytest.mark.parametrize('fenced', [False, True])
def test_request(glm, policy, fenced):
    content = '{"ok":true}'
    if fenced:
        content = '```json\n' + content + '\n```'
    message = dict(content=content, reasoning_content=QWEN_KEY)
    session = Session(Response(200, json.dumps({'choices': [{'message': message}]}).encode()))
    assert deepseek.credentials_present(glm.clock)
    with deepseek.DeepSeek(glm, session=session) as router:
        assert router.ask(['a', 'b'], policy=policy) == {'ok': True}
        assert router.last_model == 'glm-5.3-flash'
    call, = session.calls
    assert session.response.closed and not session.probes
    assert call['url'] == 'https://api.z.ai/api/coding/paas/v4/chat/completions'
    assert call['headers']['Authorization'] == 'Bearer ' + KEY
    assert call['timeout'] == (5, 60) and not call['allow_redirects']
    payload = call['json']
    assert payload['model'] == 'glm-5.3-flash' and payload['max_tokens'] == 2400
    assert payload['temperature'] == 0 and payload['stream'] is False
    assert payload['response_format'] == {'type': 'json_object'}
    assert payload['thinking'] == {'type': 'disabled'} and 'enable_thinking' not in payload
    with closing(runtime.connect(glm.active_dir)) as db:
        assert runtime.health(db, 'glm', glm.clock) == 'healthy'
        assert tuple(db.execute('SELECT provider,channel,outcome,fence_recovered FROM model_usage').fetchone()) == (
            'glm', policy.value, 'ok', fenced)
    assert QWEN_KEY not in (glm.active_dir / 'costs/usage.jsonl').read_text()


@pytest.mark.parametrize('primary', ['', '  ', 'bad\rheader', 'bad\nheader', 'bad key value', 'x' * 301])
def test_credentials(glm, monkeypatch, primary):
    monkeypatch.setenv('ZAI_CODING_PLAN_API_KEY', primary)
    assert not deepseek.credentials_present(glm.clock)
    session = Session()
    with deepseek.DeepSeek(glm, session=session) as router, pytest.raises(CollectError) as caught:
        router.ask(['a'], policy=deepseek.Policy.EXTRACTION)
    assert caught.value.reason == 'missing_credentials' and not session.calls
    monkeypatch.delenv('ZAI_CODING_PLAN_API_KEY')
    assert deepseek.glm_key() == QWEN_KEY
    monkeypatch.delenv('ZAI_API_KEY')
    assert not deepseek.credentials_present(glm.clock)


@pytest.mark.parametrize('policy', list(deepseek.Policy))
@pytest.mark.parametrize('status,code,reason', [
    (401, None, 'auth'), (403, None, 'auth'), (402, 'rate_limit_exceeded', 'insufficient_balance'),
    (429, None, 'rate_limited'), (429, 1113, 'insufficient_balance'), (200, '1113', 'insufficient_balance'),
    (400, None, 'invalid'), (404, None, 'unavailable'), (408, None, 'timeout'),
    (requests.Timeout, None, 'timeout'), (requests.ConnectionError, None, 'transport'),
])
def test_failure(glm, policy, status, code, reason, capsys, caplog):
    message = KEY + QWEN_KEY
    body = json.dumps({'error': {'code': code, 'message': message}}).encode()
    session = Session(Response(status, body)) if isinstance(status, int) else Session(error=status(message))
    with deepseek.DeepSeek(glm, session=session) as router:
        with pytest.raises(CollectError) as caught:
            router.ask(['a'], policy=policy)
        assert caught.value.reason == 'model_' + reason
        if reason in ('auth', 'rate_limited', 'insufficient_balance'):
            with pytest.raises(CollectError) as held:
                router.ask(['b'], policy=policy)
            assert held.value.reason == caught.value.reason
    assert len(session.calls) == 1 and not session.probes
    with closing(runtime.connect(glm.active_dir)) as db:
        expected = reason if reason in ('auth', 'rate_limited', 'insufficient_balance') else None
        assert runtime.health(db, 'glm', glm.clock) == expected
        assert db.execute('SELECT count(*) FROM model_usage').fetchone()[0] == 1
    assert not glm.deepseek_skipped and not glm.qwen_skipped
    exported = (glm.active_dir / 'costs/usage.jsonl').read_text()
    assert json.loads(exported)['provider'] == 'glm'
    assert json.loads(exported)['outcome'] == caught.value.reason
    diagnostics = exported + str(caught.value) + caplog.text + str(capsys.readouterr())
    assert KEY not in diagnostics and QWEN_KEY not in diagnostics


@pytest.mark.parametrize('hold', ['insufficient_balance', 'auth', 'rate_limited'])
def test_hold_expiry(glm, hold):
    session = Session(_envelope({'ok': True}))
    with closing(runtime.connect(glm.active_dir)) as db:
        runtime.remember_health(db, 'deepseek', glm.clock, 'insufficient_balance')
        runtime.remember_health(db, 'glm', glm.clock, hold)
        with deepseek.DeepSeek(glm, session=session) as router:
            with pytest.raises(CollectError) as held:
                router.ask(['a'], policy=deepseek.Policy.RANKING)
            assert held.value.reason == 'model_' + hold
            glm.clock.sleep(6 * 3600)
            if hold == 'insufficient_balance':
                with pytest.raises(CollectError):
                    router.ask(['a'], policy=deepseek.Policy.EXTRACTION)
            assert not session.calls
        with deepseek.DeepSeek(glm, session=session) as router:
            assert router.ask(['a'], policy=deepseek.Policy.EXTRACTION) == {'ok': True}
        assert len(session.calls) == 1 and not session.probes
        assert runtime.health(db, 'glm', glm.clock) == 'healthy'
        assert runtime.health_observation(db, 'deepseek', glm.clock) == ('insufficient_balance', False)
        assert runtime.health(db, 'qwen', glm.clock) is None


def test_secret_evidence(glm):
    for key in (KEY, QWEN_KEY):
        assert key not in ground.redact(key)
        assert ground.ground(key, [{'field': 'hours', 'quote': key}]) == ([], ['sensitive_evidence'])


@pytest.mark.parametrize('content', ['[]', '{"x":1,"x":2}', '```json\n{}', '{"x":NaN}'])
def test_invalid_content(glm, content):
    message = dict(content=content, reasoning_content='{}')
    session = Session(Response(200, json.dumps({'choices': [{'message': message}]}).encode()))
    with deepseek.DeepSeek(glm, session=session) as router, pytest.raises(CollectError) as error:
        router.ask(['a'], policy=deepseek.Policy.EXTRACTION)
    assert error.value.reason == 'model_invalid' and len(session.calls) == 1


def test_strict_provider_mismatch_in_glm_only(glm, monkeypatch):
    monkeypatch.setenv(deepseek.STRICT_PROVIDER_ENV, 'deepseek')  # model_only stays glm
    session = Session()
    with deepseek.DeepSeek(glm, session=session) as router:
        with pytest.raises(CollectError) as caught:
            router.ask(['a'], policy=deepseek.Policy.EXTRACTION)
        assert caught.value.reason == 'model_provider_mismatch'
        assert router.provider_mismatch and glm.provider_mismatch
    assert not session.calls and not session.probes
    with closing(runtime.connect(glm.active_dir)) as db:
        assert db.execute('SELECT count(*) FROM model_usage').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM provider_health').fetchone()[0] == 0
