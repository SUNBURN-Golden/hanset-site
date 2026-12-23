import argparse, json, sqlite3, sys, uuid
from contextlib import closing
from datetime import date
from pathlib import Path
from hanset_active.config import REPO_ROOT
from hanset_active.util.timeutil import kst_now
from .store import connect, open_active_readonly, DEFAULT_DIR, DEFAULT_ACTIVE
from .daemon import run_once, AlreadyRunning, ProcessLock
from .maintenance import PURGE_REASONS, PurgeError, entity_hygiene, purge_closed
from .snippets import DEFAULT_SNIPPETS
from .stages import Ctx, reextract as reextract_stage
from . import report

def main(argv=None):
    p = argparse.ArgumentParser(prog='hanset_twin', allow_abbrev=False)
    p.add_argument('cmd', choices=['run', 'report', 'ask', 'reextract', 'purge-closed', 'entity-hygiene'])
    p.add_argument('--twin-dir', default=str(DEFAULT_DIR))
    p.add_argument('--active-db', default=str(DEFAULT_ACTIVE))
    p.add_argument('--csv', default=str(REPO_ROOT / 'saunas.csv'))
    p.add_argument('--snippets', default=str(DEFAULT_SNIPPETS))
    p.add_argument('--date', default=None)
    p.add_argument('--reason', action='append', choices=PURGE_REASONS, help='purge-closed reason (repeatable)')
    p.add_argument('--apply', action='store_true', help='apply the requested maintenance operation')
    a = p.parse_args(argv)
    twin_dir = Path(a.twin_dir)
    db_path = twin_dir / 'twin.sqlite3'
    if a.cmd == 'entity-hygiene':
        if a.reason:
            p.error('--reason requires purge-closed')
        try:
            print(json.dumps(entity_hygiene(db_path, apply=a.apply)))
        except (AlreadyRunning, sqlite3.Error, OSError, ValueError) as exc:
            print(json.dumps({'applied': False, 'error': str(exc)}))
            return 1
        return 0
    if a.cmd == 'purge-closed':
        if not a.reason:
            p.error('purge-closed requires at least one --reason')
        try:
            with closing(connect(db_path, initialize=False)) as db, ProcessLock(twin_dir / 'daemon.lock'):
                result = purge_closed(db, a.reason, apply=a.apply)
        except (AlreadyRunning, PurgeError, sqlite3.Error, OSError, ValueError) as exc:
            print(json.dumps({'applied': False, 'error': str(exc)}))
            return 1
        print(json.dumps(result))
        return 0
    if a.reason or a.apply:
        p.error('--reason and --apply require purge-closed')
    db = connect(db_path)
    if a.cmd == 'run':
        active = open_active_readonly(a.active_db) if Path(a.active_db).exists() else None
        try:
            run_id, state, stats = run_once(db, active, csv_path=a.csv, snippets_path=a.snippets,
                                           lock_path=Path(a.twin_dir) / 'daemon.lock')
        except AlreadyRunning:
            print('already_running'); return 0
        print(json.dumps({'run_id': run_id, 'state': state, 'stats': stats}))
        return 0 if state == 'ok' else 1
    if a.cmd == 'reextract':
        if not Path(a.csv).exists():
            print(f'csv_not_found: {a.csv}', file=sys.stderr); return 1
        active = open_active_readonly(a.active_db) if Path(a.active_db).exists() else None
        run_id = uuid.uuid4().hex
        try:
            with ProcessLock(Path(a.twin_dir) / 'daemon.lock'):
                db.execute('INSERT INTO daemon_runs VALUES (?,?,NULL,?,NULL)',
                           (run_id, kst_now().isoformat(), 'running'))
                result = reextract_stage(Ctx(db, active, csv_path=a.csv, snippets_path=a.snippets, run_id=run_id))
                db.execute("UPDATE daemon_runs SET finished_at=?, state='ok', stats=? WHERE run_id=?",
                           (kst_now().isoformat(), json.dumps(result), run_id))
        except AlreadyRunning:
            print('already_running'); return 0
        except Exception as exc:
            db.execute("UPDATE daemon_runs SET finished_at=?, state='failed', stats=? WHERE run_id=?",
                       (kst_now().isoformat(), json.dumps({'error': str(exc)}), run_id))
            raise
        print(json.dumps(result))
        return 0
    if a.cmd == 'report':
        print(json.dumps(report.summary(db, date.fromisoformat(a.date) if a.date else date.today()), ensure_ascii=False, indent=1)); return 0
    from .query import q_rapid_cold_foreigner_day_pass
    print(json.dumps(q_rapid_cold_foreigner_day_pass(db, date.fromisoformat(a.date) if a.date else date.today()), ensure_ascii=False, indent=1)); return 0
