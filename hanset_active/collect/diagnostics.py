"""Read-only collector command dispatch. Never run a scheduled job or provider."""
import json
from pathlib import Path
import sqlite3

from . import CollectError, model_report
from .config import CollectSettings, DEFAULT_MODEL
from .policy_audit import run_policy_command

COMMANDS = ('source-impact', 'health', 'retries', 'usage', 'deployments', 'monthly', 'daemon-audit')


def register(modes):
    for name in COMMANDS:
        command = modes.add_parser(name, help='Offline diagnostics only')
        command.add_argument('--json', action='store_true', help='Compact JSON')
        if name == 'source-impact':
            command.add_argument('--root', type=Path, required=True, help='Isolated snapshot root')
            for option in ('policies', 'targets'):
                command.add_argument('--' + option, type=Path, action='append', default=[])
            command.add_argument('--linux', type=Path)
            command.add_argument('--seeds', type=Path)
        elif name == 'usage':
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
            command.add_argument('--baseline', type=Path, help='Operator-approved versioned criteria JSON')
            command.add_argument('--stages', type=Path, help='Per-stage execution evidence JSONL')
            command.add_argument('--retry-ticket', action='store_true',
                                 help='Include the legacy 1218a-01 inbox-rank probe')


def dispatch(args):
    try:
        root = getattr(args, 'root', None)
        active = root / 'active' if args.collect_command == 'source-impact' else args.data_dir or (root and root / 'active')
        settings = CollectSettings(active_dir=active,
                                   data_dir=root and root / 'ig', twin_dir=root and root / 'twin',
                                   model=DEFAULT_MODEL)
        name = args.collect_command
        if name == 'source-impact':
            from .schedules import DATA
            if root.resolve() == Path(DATA).resolve() or root.is_symlink():
                raise ValueError('snapshot_required')
            from .source_impact import report
            result = report(settings, policies=args.policies, targets=args.targets, linux=args.linux, seeds=args.seeds)
        elif name == 'policy':
            result = run_policy_command(settings, args)
        elif name == 'usage':
            result = model_report.usage(settings, args.day)
        elif name == 'retries':
            result = model_report.retries(settings, review_ids=args.review_ids)
        elif name in ('monthly', 'daemon-audit'):
            from .review_reports import monthly, daemon_audit
            if name == 'monthly':
                result = monthly(args.input)
            else:
                result = daemon_audit(args.queue, args.policy, args.base,
                                      baseline_path=args.baseline, stages_path=args.stages,
                                      retry_ticket=args.retry_ticket)
        else:
            from .ops_health import health, deployments
            result = health(settings) if name == 'health' else deployments(settings.data_dir.parent)
    except (CollectError, sqlite3.Error, ValueError, TypeError, IndexError, KeyError, OSError, AttributeError, RecursionError):
        result = {'state': 'error', 'reason': 'diagnostic_input_unavailable'}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=None if getattr(args, 'json', True) else 2))
    return 0 if result['state'] == 'ok' else 2
