"""Re-run current field rules over stored observation quotes and backfill the results.

No network, no blobs, no model: every observation already carries the full
facility sentence in `quote`, so re-applying `extract.fields` over stored quotes
recovers the Q1 evidence fields (rapid_cold_plunge, cold_bath_temp_c,
foreigner_policy, tattoo_policy) that older rule versions never emitted.

New rows go through `store_observation`, so they inherit the source's
venue_key/source_url/source_type/raw_id/extraction_id and re-run the same
denied/official_site/excluded guards as fresh collection. `observed_at` is the
source's original timestamp, which the gap projection may mark refresh_due.
"""
import json

from .db import deterministic_id
from .extract import fields as field_rules
from .labeling import store_observation
from .util.pii import strip_pii

TARGET_FIELDS = frozenset({'rapid_cold_plunge', 'cold_bath_temp_c', 'foreigner_policy', 'tattoo_policy'})


def _backfill_obs_id(obs, field, value):
    """Mirror `store_observation`'s deterministic obs_id exactly (dry-run parity)."""
    value_json = strip_pii(json.dumps(value, ensure_ascii=False, sort_keys=True))
    vh = deterministic_id(value_json)
    return deterministic_id(obs['venue_key'], field, vh, obs['raw_id'] or strip_pii(obs['source_url']))


def reextract_fields(db, *, apply=False, fields=(), source_fields=(), clock=None) -> dict:
    """Backfill `fields` from every stored observation quote (optionally restricted to `source_fields`)."""
    fields = frozenset(fields) if fields else TARGET_FIELDS
    source_fields = frozenset(source_fields) if source_fields else None
    before = {f: db.execute('SELECT count(*) FROM observations WHERE field=?', (f,)).fetchone()[0] for f in fields}
    added = {f: 0 for f in fields}
    scanned = 0
    sql = "SELECT * FROM observations WHERE quote IS NOT NULL AND quote != '' AND source_url IS NOT NULL"
    params = ()
    if source_fields is not None:
        sql += ' AND field IN (' + ','.join('?' for _ in source_fields) + ')'
        params = tuple(source_fields)
    for obs in db.execute(sql, params):
        scanned += 1
        for row in field_rules.extract(obs['quote']):
            field = row['field']
            if field not in fields:
                continue
            oid = _backfill_obs_id(obs, field, row['value'])
            if db.execute('SELECT 1 FROM observations WHERE obs_id=?', (oid,)).fetchone():
                continue
            if apply:
                stored = store_observation(db, obs['venue_key'],
                    dict(field=field, value=row['value'], unit=row.get('unit'), quote=row['quote'],
                         locator={**(row['locator'] or {}), 'backfill_from_obs_id': obs['obs_id']},
                         ambiguous=row['ambiguous'], extractor_version=row['extractor_version'],
                         rule_id=row['rule_id']),
                    source_url=obs['source_url'], source_type=obs['source_type'],
                    raw_id=obs['raw_id'], extraction_id=obs['extraction_id'],
                    clock=clock, observed_at=obs['observed_at'])
                if stored is None:
                    continue  # denied/revoked source: no row was added
            added[field] += 1
    after = {f: db.execute('SELECT count(*) FROM observations WHERE field=?', (f,)).fetchone()[0] for f in fields} if apply else before
    return {'state': 'applied' if apply else 'dry_run', 'scanned': scanned,
            'before': before, 'added': added, 'after': after}
