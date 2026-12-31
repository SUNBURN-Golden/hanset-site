"""Strict scheduled-provider verification and the typo->DeepSeek path."""
from contextlib import closing

import pytest

from hanset_active.collect import CollectError, deepseek, ops_health, runtime
from hanset_active.util.timeutil import FakeClock, kst_now
from tests.active_bot.test_collect_deepseek import KEY, Response, Session, _envelope, _state
from tests.active_bot.test_collect_web import _settings


@pytest.fixture(autouse=True)
def clear(monkeypatch):
    monkeypatch.delenv(deepseek.MODEL_ONLY_ENV, raising=False)
    monkeypatch.delenv(deepseek.STRICT_PROVIDER_ENV, raising=False)
    monkeypatch.delenv('DEEPSEEK_API_KEY', raising=False)
    monkeypatch.delenv('ZAI_CODING_PLAN_API_KEY', raising=False)
    monkeypatch.delenv('ZAI_API_KEY', raising=False)
    monkeypatch.delenv('HANSET_DEEPSEEK_MODEL', raising=False)


@pytest.mark.parametrize('raw,expected', [
    ('', None), (' ', None), (' GLM ', 'glm'), ('qwen', 'qwen'), ('codex', 'codex'),
    ('deepseek', 'deepseek'), ('glmm', None), ('unknown', None),
])
def test_strict_provider_selection(monkeypatch, raw, expected):
    monkeypatch.setenv(deepseek.STRICT_PROVIDER_ENV, raw)
    assert deepseek.strict_provider() == expected


def test_typo_falls_back_to_deepseek_without_strict(tmp_path, monkeypatch):
    monkeypatch.setenv(deepseek.MODEL_ONLY_ENV, 'glmm')
    monkeypatch.setenv('DEEPSEEK_API_KEY', KEY)
    assert deepseek.model_only() == 'deepseek'
    state = _state(tmp_path)
    session = Session(probe=Response(200, b'{"is_available":true}'), response=_envelope({'ok': True}))
    with deepseek.DeepSeek(state, session=session) as router:
        assert router.ask(['a'], policy=deepseek.Policy.RANKING) == {'ok': True}
        assert router.last_model == 'deepseek-flash'
        assert not router.provider_mismatch
    assert session.probes and session.calls
    with closing(runtime.connect(state.active_dir)) as db:
        assert {row[0] for row in db.execute('SELECT kind FROM model_usage')} == {'probe', 'completion'}


def test_strict_mismatch_holds_without_dispatch(tmp_path, monkeypatch):
    monkeypatch.setenv(deepseek.MODEL_ONLY_ENV, 'glm')
    monkeypatch.setenv(deepseek.STRICT_PROVIDER_ENV, 'deepseek')
    monkeypatch.setenv('ZAI_CODING_PLAN_API_KEY', KEY)
    state = _state(tmp_path)
    session = Session()
    with deepseek.DeepSeek(state, session=session) as router:
        with pytest.raises(CollectError) as caught:
            router.ask(['a'], policy=deepseek.Policy.EXTRACTION)
        assert caught.value.reason == 'model_provider_mismatch'
        assert router.provider_mismatch and state.provider_mismatch
    assert not session.calls and not session.probes
    with closing(runtime.connect(state.active_dir)) as db:
        assert db.execute('SELECT count(*) FROM model_usage').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM provider_health').fetchone()[0] == 0


def test_strict_matching_provider_still_dispatches(tmp_path, monkeypatch):
    monkeypatch.setenv(deepseek.MODEL_ONLY_ENV, 'glm')
    monkeypatch.setenv(deepseek.STRICT_PROVIDER_ENV, 'glm')
    monkeypatch.setenv('ZAI_CODING_PLAN_API_KEY', KEY)
    state = _state(tmp_path)
    session = Session(response=_envelope({'ok': True}))
    with deepseek.DeepSeek(state, session=session) as router:
        assert router.ask(['a'], policy=deepseek.Policy.EXTRACTION) == {'ok': True}
        assert not router.provider_mismatch
    assert len(session.calls) == 1


def test_deadline_holds_new_completion_and_preserves_dispatch_stop(tmp_path, monkeypatch):
    monkeypatch.setenv(deepseek.MODEL_ONLY_ENV, 'glm')
    monkeypatch.setenv('ZAI_CODING_PLAN_API_KEY', KEY)
    state = _state(tmp_path)
    session = Session(response=_envelope({'ok': True}))
    with deepseek.DeepSeek(state, session=session, deadline=state.clock.monotonic() + 30) as router:
        with pytest.raises(CollectError) as caught:
            router.ask(['a'], policy=deepseek.Policy.EXTRACTION)
        assert caught.value.reason == 'model_budget_exhausted'
        assert router.deadline_exhausted
        assert router.dispatch_stop() is None
        assert not session.calls and not session.probes
    with closing(runtime.connect(state.active_dir)) as db:
        assert db.execute('SELECT count(*) FROM model_usage').fetchone()[0] == 0


def test_ops_health_ledger_model_ok(tmp_path, monkeypatch):
    settings, clock = _settings(tmp_path), FakeClock()
    monkeypatch.setenv(deepseek.MODEL_ONLY_ENV, 'glm')
    with closing(runtime.connect(settings.active_dir)) as db:
        attempt = runtime.dispatched(db, 'glm', 'glm-5.3-flash', 'completion', clock, 10, 10)
        runtime.finished(db, attempt, 'ok')
    report = ops_health.health(settings, clock)['databases']['runtime']
    assert report['provider_expected'] == 'glm'
    assert report['provider_mismatch'] is False
    assert report['ledger_model_ok'] is True
    with closing(runtime.connect(settings.active_dir)) as db:
        attempt = runtime.dispatched(db, 'glm', 'deepseek-flash', 'completion', clock, 10, 10)
        runtime.finished(db, attempt, 'ok')
    assert ops_health.health(settings, clock)['databases']['runtime']['ledger_model_ok'] is False


def test_ops_health_ledger_model_ok_empty_and_mismatch(tmp_path, monkeypatch):
    settings, clock = _settings(tmp_path), FakeClock()
    monkeypatch.setenv(deepseek.MODEL_ONLY_ENV, 'glm')
    runtime.connect(settings.active_dir).close()
    report = ops_health.health(settings, clock)['databases']['runtime']
    assert report['ledger_model_ok'] is None and report['provider_expected'] == 'glm'
    monkeypatch.setenv(deepseek.STRICT_PROVIDER_ENV, 'deepseek')
    assert ops_health.health(settings, clock)['databases']['runtime']['provider_mismatch'] is True


def test_ops_health_ledger_model_ok_uses_recent_window(tmp_path, monkeypatch):
    # A stale non-GLM completion must fall out of the latest-100 window, so a
    # full recent GLM ledger still reports ok. Regression for the DISTINCT +
    # ORDER BY expression, which deduped before limiting and kept stale models.
    settings, clock = _settings(tmp_path), FakeClock()
    monkeypatch.setenv(deepseek.MODEL_ONLY_ENV, 'glm')
    with closing(runtime.connect(settings.active_dir)) as db:
        stale = runtime.dispatched(db, 'glm', 'deepseek-flash', 'completion', clock, 10, 10)
        runtime.finished(db, stale, 'ok')
        for _ in range(100):
            attempt = runtime.dispatched(db, 'glm', 'glm-5.3-flash', 'completion', clock, 10, 10)
            runtime.finished(db, attempt, 'ok')
    assert ops_health.health(settings, clock)['databases']['runtime']['ledger_model_ok'] is True


def test_ops_health_glm_ignores_misconfigured_deepseek_model(tmp_path, monkeypatch):
    # A bad HANSET_DEEPSEEK_MODEL must not null the GLM ledger assertion: the
    # dynamic DeepSeek model is only consulted when DeepSeek is selected.
    settings, clock = _settings(tmp_path), FakeClock()
    monkeypatch.setenv(deepseek.MODEL_ONLY_ENV, 'glm')
    monkeypatch.setenv('HANSET_DEEPSEEK_MODEL', 'not-a-real-model')
    with closing(runtime.connect(settings.active_dir)) as db:
        attempt = runtime.dispatched(db, 'glm', 'glm-5.3-flash', 'completion', clock, 10, 10)
        runtime.finished(db, attempt, 'ok')
    report = ops_health.health(settings, clock)['databases']['runtime']
    assert report['ledger_model_ok'] is True
