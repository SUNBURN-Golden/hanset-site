"""Compare *complete* daily authorizations, without persisting URLs or venue keys.

Pipe `collect inventory` to a private JSON file, then pass that file back via
`--previous`. A daily count or a top-100 plan cannot identify lost targets.
"""
from collections import Counter
from datetime import date
import json
import re
from uuid import NAMESPACE_URL, uuid5

from hanset_active.util.urls import is_excluded
from hanset_active.venues import is_article_title
from .diagnostic_db import ledger
from .plan import digest, identity, target_id
from .private_io import read

SCHEMA = 'target-inventory-v1'


def _origin(row):
    if 'tavily_specs' in row:
        return 'manual'
    if row.get('discovery_urls'):
        return 'discovery'
    if row.get('seed_urls'):
        return 'frozen_seed'
    return 'active_gap'


def _entries(inventory):
    # Same deduplication key as DailyMetrics, including authorizations outside the plan.
    return {digest(identity(t)): {'origin': _origin(t), 'target_hash': target_id(t),
                                  'has_official_urls': bool(t['official_urls'])}
            for t in inventory['authorization']}


def _previous(path, today):
    if path.suffix != '.json' or path.stat().st_size > 8_000_000:
        raise ValueError
    previous = json.loads(read(path))
    if previous['schema'] != SCHEMA or previous['state'] != 'ok':
        raise ValueError
    day = date.fromisoformat(previous['as_of'])
    rows = previous['entries']
    if day > today or len(rows) != previous['targets']:
        raise ValueError
    for key, row in rows.items():
        if (not re.fullmatch('[a-f0-9]{64}', key)
                or not re.fullmatch('[a-f0-9]{64}', row['target_hash'])
                or type(row['has_official_urls']) is not bool):
            raise ValueError
    return day, rows


def _removed_reasons(db, inventory, removed):
    """Only attribute explicit current exclusions. Do not infer from net changes."""
    articles = {r[0] for r in db.execute("SELECT venue_id FROM review_queue WHERE kind='article_title'")}
    reasons = {}
    for venue in inventory['recorded_venues']:
        key = digest(identity(venue))
        if key not in removed:
            continue
        if venue['venue_id'] in articles or is_article_title(venue['name']):
            reasons[key] = 'article_title'
        elif venue['state'] == 'closed':
            reasons[key] = 'closed'
        elif is_excluded(venue['name'], venue['venue_key']):
            reasons[key] = 'excluded'
        else:
            reasons[key] = 'no_current_authorization'
    # Only unbound discovery rows have a one-to-one, deterministic seed identity.
    for row in db.execute("""SELECT id, reject_reason FROM seed_candidates
                          WHERE status='rejected' AND matched_kind IS NULL
                          AND reject_reason IN ('foreign_listing','article_title')"""):
        seed = 'seed:' + str(uuid5(NAMESPACE_URL, 'hanset-discovery:' + row['id']))
        key = digest((seed, seed))
        if key in removed:
            reasons[key] = row['reject_reason']
    for row in inventory['disabled']:
        key = digest(identity(row))
        if key in removed:
            reasons[key] = 'disabled'
    return {key: reasons.get(key, 'identity_or_authorization_missing') for key in sorted(removed)}


def report(settings, inventory, today, previous=None):
    rows = _entries(inventory)
    result = {'schema': SCHEMA, 'state': 'ok', 'as_of': today.isoformat(),
              'targets': len(rows), 'with_official_urls': sum(r['has_official_urls'] for r in rows.values()),
              'by_origin': Counter(r['origin'] for r in rows.values()), 'entries': rows}
    if previous is not None:
        day, old = _previous(previous, today)
        added = {k: rows[k]['origin'] for k in sorted(rows.keys() - old.keys())}
        with ledger(settings.active_dir / 'active.sqlite3') as db:
            removed = _removed_reasons(db, inventory, old.keys() - rows.keys())
        common = rows.keys() & old.keys()
        result['diff'] = {
            'previous_as_of': day.isoformat(), 'net': len(rows) - len(old),
            'added': added, 'removed': removed, 'added_by_origin': Counter(added.values()),
            'removed_by_reason': Counter(removed.values()),
            'changed_targets': sorted(k for k in common if old[k]['target_hash'] != rows[k]['target_hash']),
            'lost_official_urls': sum(old[k]['has_official_urls'] and not rows[k]['has_official_urls']
                                      for k in common),
        }
    return result
