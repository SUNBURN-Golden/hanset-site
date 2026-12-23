"""Explicit maintenance for fact periods closed by branch classification."""

import json
import uuid

from hanset_active.util.timeutil import kst_now

PURGE_REASONS = ('not_a_venue', 'not_applicable')


class PurgeError(RuntimeError):
    pass


def _check_references(db):
    blocker = db.execute('''
        SELECT 'surviving fact has a superseded_by reference' AS reason, f.fact_id AS ref
        FROM facts f JOIN purge_targets t ON t.fact_id = f.superseded_by
        WHERE NOT EXISTS (SELECT 1 FROM purge_targets WHERE fact_id = f.fact_id)
        UNION ALL
        SELECT 'open review_queue row references a target fact', r.review_id
        FROM review_queue r
        WHERE r.state = 'open' AND (
            r.ref IN (SELECT fact_id FROM purge_targets)
            OR EXISTS (SELECT 1 FROM json_each(r.details, '$.fact_ids') ids
                       JOIN purge_targets t ON t.fact_id = ids.value)
        )
        UNION ALL
        SELECT 'open quality_issues row references a target fact', q.issue_id
        FROM quality_issues q JOIN purge_targets t ON t.fact_id = q.ref
        WHERE q.state = 'open'
        LIMIT 1
    ''').fetchone()
    if blocker:
        raise PurgeError(f'{blocker["reason"]} ({blocker["ref"]})')


def _conflict_changes(db):
    deletes, updates = [], []
    for row in db.execute('''
        SELECT c.conflict_id, c.state,
               (SELECT json_group_array(ids.value) FROM json_each(c.fact_ids) ids
                WHERE NOT EXISTS (SELECT 1 FROM purge_targets t WHERE t.fact_id = ids.value)) AS remaining
        FROM conflicts c
        WHERE EXISTS (SELECT 1 FROM json_each(c.fact_ids) ids
                      JOIN purge_targets t ON t.fact_id = ids.value)
    '''):
        conflict_id = row['conflict_id']
        if row['state'] == 'open':
            raise PurgeError(f'open conflict references a target fact ({conflict_id})')
        if row['remaining'] == '[]':
            deletes.append((conflict_id,))
        else:
            updates.append((row['remaining'], conflict_id))
    return deletes, updates


def _trigger(db):
    row = db.execute('''SELECT sql FROM main.sqlite_master
                        WHERE type = 'trigger' AND name = 'facts_no_delete' AND tbl_name = 'facts' ''').fetchone()
    if not row or not row['sql']:
        raise PurgeError('facts_no_delete trigger is missing')
    return row['sql']


def purge_closed(db, reasons, *, apply=False):
    """Count or purge matching closed facts while the caller holds daemon.lock."""
    by_reason = dict.fromkeys(reasons, 0)
    if not by_reason or by_reason.keys() - PURGE_REASONS:
        raise PurgeError('purge-closed requires not_a_venue or not_applicable reasons')

    started_at = kst_now().isoformat()
    with db:
        db.execute('BEGIN IMMEDIATE')
        trigger_sql = _trigger(db)
        db.execute('CREATE TEMP TABLE purge_targets (fact_id TEXT PRIMARY KEY NOT NULL, closed_reason TEXT NOT NULL)')
        db.execute('''
            INSERT INTO purge_targets
            SELECT fact_id, closed_reason FROM facts
            WHERE effective_to IS NOT NULL AND closed_reason IN (SELECT value FROM json_each(?))
        ''', (json.dumps(list(by_reason)),))
        # Closed history rows superseded into a target (same entity or sibling under the same parent) go with it.
        while db.execute('''
            INSERT INTO purge_targets
            SELECT f.fact_id, 'predecessor_of_target' FROM facts f
            JOIN purge_targets t ON t.fact_id = f.superseded_by
            JOIN facts tf ON tf.fact_id = t.fact_id
            JOIN entities fe ON fe.entity_id = f.entity_id
            JOIN entities te ON te.entity_id = tf.entity_id
            WHERE f.effective_to IS NOT NULL
              AND (f.entity_id = tf.entity_id OR fe.parent_id IS te.parent_id AND fe.parent_id IS NOT NULL)
              AND NOT EXISTS (SELECT 1 FROM purge_targets x WHERE x.fact_id = f.fact_id)
        ''').rowcount:
            pass
        by_reason.update(db.execute('SELECT closed_reason, count(*) FROM purge_targets GROUP BY closed_reason'))

        _check_references(db)
        conflict_deletes, conflict_updates = _conflict_changes(db)
        corrections = '''FROM corrections
                         WHERE old_fact_id IN (SELECT fact_id FROM purge_targets)
                            OR new_fact_id IN (SELECT fact_id FROM purge_targets)'''
        result = {
            'applied': apply,
            'reasons': list(by_reason),
            'facts_deleted': sum(by_reason.values()),
            'by_reason': by_reason,
            'corrections_deleted': db.execute('SELECT count(*) ' + corrections).fetchone()[0],
            'conflicts_deleted': len(conflict_deletes),
            'conflicts_updated': len(conflict_updates),
        }
        if apply:
            if result['facts_deleted']:
                db.execute('DELETE ' + corrections)
                db.executemany('DELETE FROM conflicts WHERE conflict_id = ?', conflict_deletes)
                db.executemany('UPDATE conflicts SET fact_ids = ? WHERE conflict_id = ?', conflict_updates)
                db.execute('DROP TRIGGER main.facts_no_delete')
                deleted = db.execute('DELETE FROM facts WHERE fact_id IN (SELECT fact_id FROM purge_targets)').rowcount
                if deleted != result['facts_deleted']:
                    raise PurgeError('deleted fact count differs from the target count')
                # Use execute so trigger restoration stays inside the deletion transaction.
                db.execute(trigger_sql)
                if _trigger(db) != trigger_sql:
                    raise PurgeError('facts_no_delete trigger SQL changed during restoration')
            db.execute('INSERT INTO daemon_runs(run_id, started_at, finished_at, state, stats) VALUES (?,?,?,?,?)',
                       (uuid.uuid4().hex, started_at, kst_now().isoformat(), 'ok',
                        json.dumps({'command': 'purge-closed', **result})))
        db.execute('DROP TABLE temp.purge_targets')
        return result


HYGIENE_VERSION = 'entity_hygiene_data_v1'


def _hygiene_metrics(db):
    def count(table, where='1'):
        return db.execute(f'SELECT count(*) FROM {table} WHERE {where}').fetchone()[0]

    migrated = count('sqlite_master', "name='entity_exclusions'")
    entities = 'eligible_entities' if migrated else 'entities'

    def statuses(condition):
        totals = dict(db.execute(f'SELECT status,count(*) FROM facts WHERE {condition} GROUP BY status'))
        return {key: totals.get(key, 0) for key in ('fact', 'source_claim', 'unverified')}

    return {
        'branches': count(entities, "entity_type='branch'"),
        'brand_venues': count(entities, "entity_type='venue' AND kind LIKE 'brand:%'"),
        'non_sauna_branch_suspect': count('quality_issues', "state='open' AND check_id='non_sauna_branch_suspect'"),
        'excluded_domain_brand': count('quality_issues', "state='open' AND check_id='excluded_domain_brand'"),
        'service_views': count('service_views'),
        'open': statuses('effective_to IS NULL'),
        'non_superseded': statuses('superseded_by IS NULL'),
        'entities': count('entities'),
        'facts': count('facts'),
        'cached_views': count('service_view_cache' if migrated else 'service_views'),
        'corrections': count('corrections'),
        'exclusions': count('entity_exclusions') if migrated else 0,
        'subject_rejections': count('subject_rejections') if migrated else 0,
    }


def _integrity(db):
    if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or db.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('Twin integrity or foreign key check failed')


def _exclude_brands(db, at):
    from .ontology import invalid_brand
    rows = db.execute("""SELECT entity_id, kind FROM eligible_entities
                         WHERE entity_type='venue' AND kind LIKE 'brand:%'""").fetchall()
    db.executemany("INSERT INTO entity_exclusions VALUES (?,'excluded_domain_brand',?,?)",
                   ((eid, at, HYGIENE_VERSION) for eid, kind in rows if invalid_brand(kind)))


def _migrate_entities(db, before, at):
    from . import ontology, stages, store

    with db:
        db.execute('BEGIN IMMEDIATE')
        store.migrate(db)
        db.execute('CREATE TEMP TABLE prior_closed AS SELECT * FROM facts WHERE effective_to IS NOT NULL')
        db.execute('CREATE TEMP TABLE prior_cache AS SELECT branch_id FROM service_view_cache')
        _exclude_brands(db, at)
        exclusions = stages.reject_ineligible_subjects(db, at)
        stages._close_inapplicable_facts(db, at, exclusions=exclusions)
        ontology.refresh_conflicts(db)
        ctx = stages.Ctx(db, None, csv_path='.', run_id=HYGIENE_VERSION)
        stages.recompute_views(ctx, None)
        stages.quality_check(ctx, None)
        after = _hygiene_metrics(db)
        if (any(before[key] != after[key] for key in ('entities', 'facts', 'non_superseded'))
                or after['branches'] != after['service_views'] or after['excluded_domain_brand']
                or db.execute('SELECT * FROM prior_closed EXCEPT SELECT * FROM facts LIMIT 1').fetchone()
                or db.execute('SELECT branch_id FROM prior_cache EXCEPT SELECT branch_id FROM service_view_cache LIMIT 1').fetchone()
                or db.execute('SELECT 1 FROM facts WHERE effective_to < effective_from LIMIT 1').fetchone()
                or db.execute('''SELECT 1 FROM facts JOIN excluded_subtrees USING(entity_id)
                                 WHERE effective_to IS NULL LIMIT 1''').fetchone()):
            raise ValueError('Entity hygiene preservation or coverage check failed')
        db.execute('INSERT INTO schema_version VALUES (?,?)', (HYGIENE_VERSION, at))
        _integrity(db)
    return after


def entity_hygiene(path, *, apply=False):
    """Simulate on a memory snapshot or apply once under the daemon lock."""
    from contextlib import closing
    import sqlite3
    from .daemon import ProcessLock
    from .store import connect

    with ProcessLock(path.parent / 'daemon.lock'), closing(connect(path, initialize=False)) as db:
        now = kst_now()
        before = _hygiene_metrics(db)
        result = {'before': before, 'applied': False}
        if db.execute('SELECT 1 FROM schema_version WHERE version=?', (HYGIENE_VERSION,)).fetchone():
            return dict(result, after=before, already_applied=True)
        if apply:
            backup = path.with_name(f'{path.name}.backup-{now:%Y%m%d}-pre-entity-hygiene')
            # Exclusive creation prevents clobbering even an incomplete previous backup.
            backup.touch(mode=0o600, exist_ok=False)
            with closing(sqlite3.connect(backup)) as copy:
                db.backup(copy)
                _integrity(copy)
                if _hygiene_metrics(copy) != before:
                    raise ValueError('Backup metrics mismatch')
            result['backup'] = str(backup)
            after = _migrate_entities(db, before, now.isoformat())
            result['applied'] = True
        else:
            with closing(connect(':memory:', initialize=False)) as copy:
                db.backup(copy)
                after = _migrate_entities(copy, before, now.isoformat())
        result['after'] = after
        result['changes'] = {key: after[key] - before[key] for key in ('exclusions', 'subject_rejections', 'corrections')}
        result['changes']['closed_periods'] = sum(before['open'].values()) - sum(after['open'].values())
        return result
