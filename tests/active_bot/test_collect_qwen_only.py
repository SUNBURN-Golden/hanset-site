import pytest

from hanset_active.collect import CollectError, deepseek


class _State:
    pass


def _router(monkeypatch, calls):
    router = deepseek.DeepSeek.__new__(deepseek.DeepSeek)
    router.state = _State()
    router.state.clock = None
    router.state.active_dir = None
    router._legacy_export_pending = False
    router.last_model = None
    monkeypatch.setattr(router, '_ask_qwen', lambda db, key, *batch: calls.append(('qwen', key)) or {'ok': 1})
    monkeypatch.setattr(router, '_extract', lambda *a: calls.append(('extract',)) or {'ok': 2})
    monkeypatch.setattr(router, '_rank', lambda *a: calls.append(('rank',)) or {'ok': 3})
    monkeypatch.setattr(router, '_complete_deepseek',
                        lambda db, key, batch, policy: calls.append(('deepseek', key, policy)) or {'ok': 4})
    return router


class _DB:
    def close(self):
        pass


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr(deepseek.runtime, 'connect', lambda _d: _DB())
    monkeypatch.setattr(deepseek.runtime, 'usage_index_ready', lambda _db: True)
    monkeypatch.setattr(deepseek.runtime, 'export_usage', lambda *a, **k: None)
    monkeypatch.setattr(deepseek, 'deepseek_key', lambda: 'ds')
    monkeypatch.setattr(deepseek.DeepSeek, '_deepseek_hold', lambda self, db, key: None)


@pytest.mark.parametrize('policy', list(deepseek.Policy))
def test_qwen_only_skips_deepseek_and_codex(monkeypatch, patched, policy):
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', 'qwen')
    monkeypatch.setattr(deepseek, 'eligible_qwen_key', lambda _c: 'qk')
    calls = []
    assert _router(monkeypatch, calls).ask(['doc'], policy=policy) == {'ok': 1}
    assert calls == [('qwen', 'qk')]


def test_qwen_only_without_key_fails_closed(monkeypatch, patched):
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', 'qwen')
    monkeypatch.setattr(deepseek, 'eligible_qwen_key', lambda _c: '')
    calls = []
    with pytest.raises(CollectError):
        _router(monkeypatch, calls).ask(['doc'], policy=deepseek.Policy.EXTRACTION)
    assert calls == []


def test_default_is_deepseek_only(monkeypatch):
    monkeypatch.delenv('HANSET_COLLECT_MODEL_ONLY', raising=False)
    assert deepseek.model_only() == 'deepseek'


@pytest.mark.parametrize('policy', list(deepseek.Policy))
def test_deepseek_only_skips_qwen_and_codex(monkeypatch, patched, policy):
    monkeypatch.delenv('HANSET_COLLECT_MODEL_ONLY', raising=False)
    monkeypatch.setattr(deepseek, 'eligible_qwen_key', lambda _c: 'qk')
    calls = []
    assert _router(monkeypatch, calls).ask(['doc'], policy=policy) == {'ok': 4}
    assert calls == [('deepseek', 'ds', policy)]


def test_deepseek_only_without_key_fails_closed(monkeypatch, patched):
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', 'deepseek')
    monkeypatch.setattr(deepseek, 'deepseek_key', lambda: '')
    monkeypatch.setattr(deepseek, 'eligible_qwen_key', lambda _c: 'qk')
    calls = []
    with pytest.raises(CollectError) as info:
        _router(monkeypatch, calls).ask(['doc'], policy=deepseek.Policy.EXTRACTION)
    assert info.value.reason == 'missing_credentials'
    assert calls == []


@pytest.mark.parametrize('hold', ['model_rate_limited', 'model_insufficient_balance', 'model_unavailable'])
def test_deepseek_only_hold_stops_without_fallback(monkeypatch, patched, hold):
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', 'deepseek')
    monkeypatch.setattr(deepseek, 'eligible_qwen_key', lambda _c: 'qk')
    monkeypatch.setattr(deepseek.DeepSeek, '_deepseek_hold', lambda self, db, key: hold)
    calls = []
    with pytest.raises(CollectError) as info:
        _router(monkeypatch, calls).ask(['doc'], policy=deepseek.Policy.EXTRACTION)
    assert info.value.reason == hold
    assert calls == []


@pytest.mark.parametrize('reason', ['model_rate_limited', 'model_insufficient_balance', 'model_timeout'])
def test_deepseek_only_failure_does_not_fall_back(monkeypatch, patched, reason):
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', 'deepseek')
    monkeypatch.setattr(deepseek, 'eligible_qwen_key', lambda _c: 'qk')
    calls = []
    router = _router(monkeypatch, calls)

    def fail(db, key, batch, policy):
        calls.append(('deepseek', key, policy))
        raise CollectError(reason)

    monkeypatch.setattr(router, '_complete_deepseek', fail)
    with pytest.raises(CollectError) as info:
        router.ask(['doc'], policy=deepseek.Policy.EXTRACTION)
    assert info.value.reason == reason
    assert calls == [('deepseek', 'ds', deepseek.Policy.EXTRACTION)]


def test_empty_restores_chain(monkeypatch, patched):
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', '')
    monkeypatch.setattr(deepseek, 'eligible_qwen_key', lambda _c: 'qk')
    calls = []
    assert _router(monkeypatch, calls).ask(['doc'], policy=deepseek.Policy.EXTRACTION) == {'ok': 2}
    assert calls == [('extract',)]
