import sys
from types import SimpleNamespace
from hanset_active import preflight


def test_browser_executables_present_true(monkeypatch, tmp_path):
    chromium = tmp_path / 'chromium-1248' / 'chrome-linux64' / 'chrome'
    chromium.parent.mkdir(parents=True)
    chromium.write_bytes(b'x')
    shell = tmp_path / 'chromium_headless_shell-1248' / 'chrome-headless-shell-linux64' / 'chrome-headless-shell'
    shell.parent.mkdir(parents=True)
    shell.write_bytes(b'x')
    monkeypatch.setattr(preflight, '_browser_executables',
                        lambda: {'chromium': chromium, 'headless_shell': shell})
    assert preflight.browser_executables_present() is True


def test_browser_executables_present_false_missing_shell(monkeypatch, tmp_path):
    chromium = tmp_path / 'chromium-1248' / 'chrome-linux64' / 'chrome'
    chromium.parent.mkdir(parents=True)
    chromium.write_bytes(b'x')
    shell = tmp_path / 'chromium_headless_shell-1248' / 'chrome-headless-shell-linux64' / 'chrome-headless-shell'
    monkeypatch.setattr(preflight, '_browser_executables',
                        lambda: {'chromium': chromium, 'headless_shell': shell})
    assert preflight.browser_executables_present() is False


def test_browser_executables_present_without_headless_shell_layout(monkeypatch, tmp_path):
    chromium = tmp_path / 'other-1' / 'chrome-linux64' / 'chrome'
    chromium.parent.mkdir(parents=True)
    chromium.write_bytes(b'x')
    monkeypatch.setattr(preflight, '_browser_executables',
                        lambda: {'chromium': chromium, 'headless_shell': None})
    assert preflight.browser_executables_present() is True


def test_browser_executables_present_playwright_unavailable(monkeypatch):
    monkeypatch.setattr(preflight, '_browser_executables', lambda: None)
    assert preflight.browser_executables_present() is False


def test_headless_shell_derivation(tmp_path):
    chromium_dir = tmp_path / 'chromium-1248' / 'chrome-linux64'
    chromium_dir.mkdir(parents=True)
    chromium = chromium_dir / 'chrome'
    chromium.write_bytes(b'x')
    shell_dir = tmp_path / 'chromium_headless_shell-1248' / 'chrome-headless-shell-linux64'
    shell_dir.mkdir(parents=True)
    shell = shell_dir / 'chrome-headless-shell'
    shell.write_bytes(b'x')
    assert preflight._derive_headless_shell(chromium) == shell


def test_headless_shell_derivation_without_sibling(tmp_path):
    chromium_dir = tmp_path / 'chromium-1248' / 'chrome-linux64'
    chromium_dir.mkdir(parents=True)
    chromium = chromium_dir / 'chrome'
    chromium.write_bytes(b'x')
    expected = (tmp_path / 'chromium_headless_shell-1248'
                / 'chrome-headless-shell-linux64' / 'chrome-headless-shell')
    assert preflight._derive_headless_shell(chromium) == expected
    assert not expected.exists()


def test_browser_executables_present_false_missing_shell_derived(monkeypatch, tmp_path):
    chromium = tmp_path / 'chromium-1248' / 'chrome-linux64' / 'chrome'
    chromium.parent.mkdir(parents=True)
    chromium.write_bytes(b'x')
    monkeypatch.setattr(preflight, '_browser_executables',
                        lambda: {'chromium': chromium,
                                 'headless_shell': preflight._derive_headless_shell(chromium)})
    assert preflight.browser_executables_present() is False


def test_environment_warns_on_missing(monkeypatch, tmp_path):
    chromium = tmp_path / 'chromium-1248' / 'chrome-linux64' / 'chrome'
    shell = tmp_path / 'chromium_headless_shell-1248' / 'chrome-headless-shell-linux64' / 'chrome-headless-shell'
    monkeypatch.setattr(preflight, '_browser_executables',
                        lambda: {'chromium': chromium, 'headless_shell': shell})
    env = preflight.environment()
    assert env['browser_found'] is False
    assert 'chromium' in env['browser_warning'] and 'headless_shell' in env['browser_warning']
    assert set(env['browser_missing']) == {'chromium', 'headless_shell'}


def test_environment_playwright_unavailable(monkeypatch):
    monkeypatch.setattr(preflight, '_browser_executables', lambda: None)
    env = preflight.environment()
    assert env['browser_found'] is False
    assert env['browser_warning'] == 'playwright unavailable'
    assert env['browser_missing'] == ['chromium', 'headless_shell']


def test_ensure_browser_installed_once_per_process(monkeypatch):
    calls = []
    monkeypatch.setattr(preflight, '_BROWSER_INSTALL_DONE', False)
    monkeypatch.setattr(preflight, 'browser_executables_present', lambda: False)
    def run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(preflight.subprocess, 'run', run)
    assert preflight.ensure_browser_installed() is False
    assert preflight.ensure_browser_installed() is False
    assert len(calls) == 1
    assert calls[0][:3] == [sys.executable, '-m', 'playwright'] and 'chromium' in calls[0]


def test_ensure_browser_installed_never_raises(monkeypatch):
    monkeypatch.setattr(preflight, '_BROWSER_INSTALL_DONE', False)
    monkeypatch.setattr(preflight, 'browser_executables_present', lambda: False)
    def run(cmd, **kwargs):
        raise OSError('no network')
    monkeypatch.setattr(preflight.subprocess, 'run', run)
    assert preflight.ensure_browser_installed() is False
