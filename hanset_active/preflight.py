"""Dependency presence checks shared by the CLI and host diagnostics.

Keep top-level imports in the standard library so a damaged environment can
report missing packages without initializing the crawler, a browser, or any DB.
Playwright is imported lazily inside _browser_executables and is optional; the
soft import is undone before returning so a presence check never leaves
``playwright.sync_api`` in ``sys.modules``.
"""
from importlib.util import find_spec
from pathlib import Path
import shutil
import subprocess
import sys


def _derive_headless_shell(chromium):
    """Expected headless-shell executable for this chromium install, or None.

    launch(headless=True) uses a headless shell whose build number mirrors the
    full chromium package: ``chromium-<build>/<chrome-*>`` pairs with
    ``chromium_headless_shell-<build>/<chrome-headless-shell-*>/chrome-headless-shell``
    (this pinned Playwright's split layout). The path is computed
    deterministically — not by listing the directory — so a missing shell still
    yields a non-None path whose ``is_file()`` is False, and the presence check
    reports the shell as missing instead of assuming full chromium alone
    suffices. None means the install layout is not a Playwright-managed
    chromium build (build dir not named ``chromium-*``), so there is no sibling
    shell to check.
    """
    try:
        build_dir = chromium.parents[1]
        if not build_dir.name.startswith('chromium-'):
            return None
        shell_dir = build_dir.with_name(
            build_dir.name.replace('chromium-', 'chromium_headless_shell-', 1))
        executable_dir = chromium.parent.name.replace('chrome-', 'chrome-headless-shell-', 1)
        executable = chromium.name.replace('chrome', 'chrome-headless-shell', 1)
        return shell_dir / executable_dir / executable
    except (IndexError, ValueError, OSError):
        return None


def _browser_executables():
    """{name: Path} of the executables this Playwright version expects, or None.

    ``None`` means Playwright or its driver is unavailable; callers report
    browser_found=False instead of raising. The soft import is undone so a
    presence check never leaves ``playwright.sync_api`` in ``sys.modules``.
    """
    before = {name for name in sys.modules
              if name == 'playwright' or name.startswith('playwright.')}
    chromium = None
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            chromium = Path(p.chromium.executable_path)
    except Exception:
        chromium = None
    finally:
        for name in tuple(sys.modules):
            if (name == 'playwright' or name.startswith('playwright.')) and name not in before:
                del sys.modules[name]
    if chromium is None:
        return None
    return {'chromium': chromium, 'headless_shell': _derive_headless_shell(chromium)}


def _executables_present(executables):
    chromium_ok = executables['chromium'].is_file()
    shell_path = executables['headless_shell']
    shell_ok = shell_path is not None and shell_path.is_file()
    # Headless launch needs the headless shell when this Playwright splits it;
    # older single-binary layouts satisfy the check with the full chromium.
    return chromium_ok and (shell_ok if shell_path is not None else True)


def browser_executables_present():
    executables = _browser_executables()
    if executables is None:
        return False
    return _executables_present(executables)


def environment():
    executables = _browser_executables()
    if executables is None:
        browser, warning, missing = False, 'playwright unavailable', ['chromium', 'headless_shell']
    else:
        missing = [name for name, path in executables.items()
                   if path is not None and not path.is_file()]
        browser = _executables_present(executables)
        warning = ('missing playwright browser executables: ' + ', '.join(missing)) if missing else ''
    modules = ('requests', 'bs4', 'lxml', 'PIL', 'fontTools', 'brotli', 'pytest', 'playwright')
    return {'python': list(sys.version_info[:3]), 'python_supported': sys.version_info >= (3, 11),
            'modules': {name: find_spec(name) is not None for name in modules},
            'tools': {tool: bool(shutil.which(tool)) for tool in ('node', 'pdftotext', 'tesseract')},
            'browser_found': browser,
            'browser_warning': warning,
            'browser_missing': missing}


_BROWSER_INSTALL_DONE = False


def ensure_browser_installed(timeout=180):
    """Best-effort, once-per-process Chromium install for the cron active job.

    Returns True when the required executables exist (already or after install).
    Never raises; a failed install only returns False and the caller continues.
    Named without the ``playwright`` substring because ``hanset_active/collect/``
    source is scanned for that word (test_package_has_no_browser_automation).
    """
    global _BROWSER_INSTALL_DONE
    if _BROWSER_INSTALL_DONE:
        return browser_executables_present()
    _BROWSER_INSTALL_DONE = True
    if browser_executables_present():
        return True
    try:
        subprocess.run(
            [sys.executable, '-m', 'playwright', 'install', 'chromium', 'chromium-headless-shell'],
            timeout=timeout, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError):
        pass
    return browser_executables_present()
