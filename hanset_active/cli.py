"""Command line interface for the independent active collection data store."""
import argparse
import json
import sqlite3
from pathlib import Path
from .config import Settings
from .db import connect
from .fetcher import Fetcher
from . import venues
from .runner import run
from .report import report, status, export_service_data, sanitize_output
from .connectors.instagram import InstagramConnector, ConnectorPaused
from .util.pii import strip_pii
from .maintenance import prune_offsite_followups



def _nonnegative(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError('must be nonnegative')
    return number

def parser():
    p = argparse.ArgumentParser(prog='python -m hanset_active')
    p.add_argument('--data-dir',type=Path)
    p.add_argument('--profile',type=Path)
    commands = p.add_subparsers(dest='command',required=True)
    commands.add_parser('init')
    seed = commands.add_parser('seed')
    seed.add_argument('--refreeze',action='store_true')
    seed.add_argument('--csv',action='append',default=[],type=Path)
    seed.add_argument('--approved-sources',type=Path,default=Path('/workspace/hanset-collector/approved_sources.json'))
    from .discover.seeds import SOURCES, SOURCE_ALIASES
    seeds = commands.add_parser('seeds')
    discover = seeds.add_subparsers(dest='seeds_command', required=True).add_parser('discover')
    discover.add_argument('--source', action='append', choices=(*SOURCES, *SOURCE_ALIASES))
    discover.add_argument('--max-calls', type=_nonnegative)
    r = commands.add_parser('run')
    r.add_argument('--max-minutes',type=float)
    r.add_argument('--max-requests',type=int)
    r.add_argument('--classes')
    r.add_argument('--dry-run',action='store_true')
    commands.add_parser('status')
    commands.add_parser('report').add_argument('--json',action='store_true')
    commands.add_parser('gaps').add_argument('--venue')
    commands.add_parser('tasks')
    commands.add_parser('failures')
    commands.add_parser('prune-followups').add_argument('--apply',action='store_true')
    commands.add_parser('export-service-data').add_argument('--out',type=Path,required=True)
    commands.add_parser('ig-stub-check')
    reex = commands.add_parser('reextract-fields')
    reex.add_argument('--apply', action='store_true')
    reex.add_argument('--field', action='append', default=[])
    reex.add_argument('--source-field', action='append', default=[])
    collect = commands.add_parser('collect')
    modes = collect.add_subparsers(dest='collect_command', required=True)
    from .collect import published_gaps, diagnostics, first_evidence
    from .collect.policy_audit import add_policy_commands
    published_gaps.register(modes)
    first_evidence.register(modes)
    diagnostics.register(modes)
    web = modes.add_parser('web')
    web.add_argument('--targets', type=Path)
    ingest = modes.add_parser('ingest')
    ingest.add_argument('--inbox', type=Path)
    modes.add_parser('status')
    report = modes.add_parser('report')
    report.add_argument('--policy', type=Path)
    modes.add_parser('reconcile-report')
    promote = modes.add_parser('promote')
    promote.add_argument('--policy', type=Path, required=True)
    promote.add_argument('--dry-run', action='store_true')
    policy = modes.add_parser('policy')
    policy_modes = policy.add_subparsers(dest='policy_command', required=True)
    add_policy_commands(policy_modes)
    propose = policy_modes.add_parser('propose')
    propose.add_argument('--out', type=Path, required=True)
    backfill = modes.add_parser('backfill')
    backfill.add_argument('--dry-run', action='store_true', required=True)
    plan = modes.add_parser('plan-gaps')
    plan.add_argument('--ranking', choices=('model', 'local'), default='model')
    detect = modes.add_parser('detect-changes')
    detect.add_argument('--dry-run', action='store_true')
    detect.add_argument('--rebaseline', action='store_true')
    export = modes.add_parser('export-changes')
    export.add_argument('--as-of')
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    if args.command == 'collect':
        return _collect_main(args)
    options = {k:v for k,v in {'data_dir':args.data_dir,'profile_path':args.profile}.items() if v is not None}
    try:
        settings = Settings(**options)
        db = connect(settings.data_dir/'active.sqlite3', create=args.command == 'init')
        try:
            command = args.command
            if command=='init': result = {'state':'initialized'}
            elif command=='seed':
                paths = args.csv or [p for name in ('saunas.csv','boxes.csv') if (p:=Path(__file__).resolve().parents[1]/name).is_file()]
                result = {'seed_id':venues.seed(db,paths=paths,approved_sources=args.approved_sources,refreeze=args.refreeze)}
            elif command=='seeds':
                from .discover.seeds import discover
                result = discover(settings, db, sources=args.source, max_calls=args.max_calls)
                print(json.dumps(result, ensure_ascii=False))
                return 0
            elif command=='run':
                fetcher = Fetcher(settings,db)
                try: result = run(fetcher,max_minutes=args.max_minutes,max_requests=args.max_requests,classes=args.classes,dry_run=args.dry_run)
                finally: fetcher.close()
            elif command=='status': result = status(db)
            elif command=='prune-followups': result = prune_offsite_followups(db,apply=args.apply)
            elif command=='report': result = report(db)
            elif command=='gaps':
                result = [dict(r) for r in db.execute('SELECT g.*,v.name FROM gaps g JOIN venues v USING(venue_id)') if not args.venue or args.venue in (r['name'],r['venue_id'])]
            elif command in ('tasks','failures'): result = [dict(r) for r in db.execute('SELECT * FROM '+command)]
            elif command=='export-service-data': result = {'files':export_service_data(db,args.out)}
            elif command=='reextract-fields':
                from .reextract_fields import reextract_fields
                result = reextract_fields(db, apply=args.apply, fields=args.field, source_fields=args.source_field)
            else:
                try: InstagramConnector().read_profile('')
                except ConnectorPaused: result = {'state':'paused'}
                else: result = {'state':'stub_only'}
            print(json.dumps(sanitize_output(result),ensure_ascii=False,indent=2))
        finally: db.close()
    except sqlite3.Error:
        print(json.dumps({'error': 'active_authorization_unavailable'}))
        return 2
    except (ValueError,OSError) as error:
        print(json.dumps({'error':strip_pii(str(error))}))
        return 2
    return 0


def _collect_main(args):
    """Dispatch before the active collector opens its store for unrelated commands."""
    from .collect import CollectError
    from .collect.service import _review_error, load_settings, public_result, run_ingest, run_promote, run_report, run_status, run_web
    from .collect import diagnostics, published_gaps, first_evidence
    from .collect.ground import offline_diagnostics
    if args.collect_command in diagnostics.COMMANDS or args.collect_command in ('gaps', 'inventory') or (
            args.collect_command == 'policy' and args.policy_command != 'propose') or (
            args.collect_command == 'first-evidence'):
        with offline_diagnostics():
            if args.collect_command in ('gaps', 'inventory'):
                return published_gaps.dispatch(args)
            if args.collect_command == 'first-evidence':
                return first_evidence.dispatch(args)
            return diagnostics.dispatch(args)
    counts_command = args.collect_command in ('policy', 'backfill')
    review_command = counts_command or args.collect_command in (
        'report', 'promote', 'detect-changes', 'export-changes', 'reconcile-report')
    try:
        options = {'active_dir': args.data_dir} if args.data_dir else {}
        if review_command:
            # Offline evidence review does not depend on model configuration.
            from .collect.config import DEFAULT_MODEL
            options['model'] = DEFAULT_MODEL
        settings = load_settings(**options)
        if args.collect_command == 'web':
            result = run_web(settings, targets_path=args.targets)
        elif args.collect_command == 'plan-gaps':
            from .collect.plan import run_plan
            result = run_plan(settings, ranking=args.ranking)
        elif args.collect_command == 'ingest':
            result = run_ingest(settings, inbox_file=args.inbox)
        elif counts_command:
            from .collect.promotion_ops import run_backfill, run_policy_propose
            result = (run_backfill(settings) if args.collect_command == 'backfill'
                      else run_policy_propose(settings, out=args.out))
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result['state'] == 'ok' else 2
        elif args.collect_command in ('detect-changes', 'export-changes'):
            from .collect.service import run_detect_changes, run_export_changes
            if args.collect_command == 'detect-changes':
                result = run_detect_changes(settings, dry_run=args.dry_run, rebaseline=args.rebaseline)
            else:
                result = run_export_changes(settings, as_of=args.as_of)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result.get('state') == 'ok' else 2
        elif args.collect_command in ('report', 'promote', 'reconcile-report'):
            if args.collect_command == 'promote':
                result = run_promote(settings, policy_path=args.policy, dry_run=args.dry_run)
            elif args.collect_command == 'reconcile-report':
                from .collect.service import run_reconcile_report
                result = run_reconcile_report(settings)
            else:
                result = run_report(settings, policy_path=args.policy)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result.get('state') == 'ok' else 2
        else:
            result = run_status(settings)
    except CollectError as error:
        result = ({'state': 'error', 'reason': error.reason} if counts_command else
                  _review_error(error.reason) if review_command else
                  public_result({'state': 'error', 'reason': error.reason, 'success': False, 'collected': False, 'mode': 'web'}))
    except Exception:
        result = ({'state': 'error', 'reason': 'runtime_error'} if counts_command else
                  _review_error('runtime_error') if review_command else
                  public_result({'state': 'error', 'reason': 'runtime_error', 'success': False, 'collected': False, 'mode': 'web'}))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get('state') in {'done', 'already_complete', 'already_running', 'idle'} else 2
