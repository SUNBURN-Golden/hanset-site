"""Dependency presence checks shared by the CLI and host diagnostics.

Keep imports in the standard library so a damaged environment can report
missing packages without initializing the crawler, a browser, or any DB.
"""
from importlib.util import find_spec
from pathlib import Path
import shutil
import sys


def environment():
    browser = bool(shutil.which('chromium') or shutil.which('google-chrome')
                   or any((Path.home() / '.cache/ms-playwright').glob('chromium*/**/chrome')))
    modules = ('requests', 'bs4', 'lxml', 'PIL', 'fontTools', 'brotli', 'pytest', 'playwright')
    return {'python': list(sys.version_info[:3]), 'python_supported': sys.version_info >= (3, 11),
            'modules': {name: find_spec(name) is not None for name in modules},
            'tools': {tool: bool(shutil.which(tool)) for tool in ('node', 'pdftotext', 'tesseract')},
            'browser_found': browser}
