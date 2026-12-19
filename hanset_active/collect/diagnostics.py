"""Read-only collector command dispatch. Never run a scheduled job or provider."""
import json
from pathlib import Path
import sqlite3

from . import CollectError, model_report
from .config import CollectSettings, DEFAULT_MODEL
from .policy_audit import run_policy_command

COMMANDS = ('health', 'retries', 'usage', 'deployments', 'monthly', 'daemon-audit')


def register(modes):
    for name in COMMANDS:
        command = modes.add_parser(name, help='Offline diagnostics only')
        command.add_argument('--json', action='store_true', help='Compact JSON')
        if name == 'usage':
            command.add_argument('--day', help='KST YYYY-MM-DD (default all dates)')
        elif name == 'retries':
            command.add_argument('--report', action='store_true', required=True)
            command.add_argument('--review-ids', action='store_true',
                                 help='Include stable hashes of retries requiring review')
        elif name in ('health', 'deployments'):
            command.add_argument('--root', type=Path, help='Operations data root')
        elif name == 'monthly':
            command.add_argument('--input', type=Path, required=True, help='Approved aggregate CSV')
        elif name == 'daemon-audit':
            command.add_argument('--queue', type=Path, required=True)
            command.add_argument('--policy', type=Path, required=True)
            command.add_argument('--base', required=True, help='Expected checkout revision')


def dispatch(args):
    try:
        root = getattr(args, 'root', None)
        settings = CollectSettings(active_dir=args.data_dir or (root and root / 'active'),
                                   data_dir=root and root / 'ig', twin_dir=root and root / 'twin',
                                   model=DEFAULT_MODEL)
        name = args.collect_command
        if name == 'policy':
            result = run_policy_command(settings, args)
        elif name == 'usage':
            result = model_report.usage(settings, args.day)
        elif name == 'retries':
            result = model_report.retries(settings, review_ids=args.review_ids)
        elif name in ('monthly', 'daemon-audit'):
            from .review_reports import monthly, daemon_audit
            result = monthly(args.input) if name == 'monthly' else daemon_audit(args.queue, args.policy, args.base)
        else:
            from .ops_health import health, deployments
            result = health(settings) if name == 'health' else deployments(settings.data_dir.parent)
    except (CollectError, sqlite3.Error, ValueError, TypeError, IndexError, KeyError, OSError, AttributeError, RecursionError):
        result = {'state': 'error', 'reason': 'diagnostic_input_unavailable'}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=None if getattr(args, 'json', True) else 2))
    return 0 if result['state'] == 'ok' else 2
