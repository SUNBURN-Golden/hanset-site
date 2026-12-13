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


def test_default_is_qwen_only(monkeypatch):
    monkeypatch.delenv('HANSET_COLLECT_MODEL_ONLY', raising=False)
    assert deepseek.model_only() == 'qwen'


def test_empty_restores_chain(monkeypatch, patched):
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', '')
    monkeypatch.setattr(deepseek, 'eligible_qwen_key', lambda _c: 'qk')
    calls = []
    assert _router(monkeypatch, calls).ask(['doc'], policy=deepseek.Policy.EXTRACTION) == {'ok': 2}
    assert calls == [('extract',)]
