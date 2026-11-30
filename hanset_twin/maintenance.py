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
