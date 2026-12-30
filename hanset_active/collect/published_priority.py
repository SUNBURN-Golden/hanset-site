"""Read-only Finder restrictions, separate from the complete receipt inventory."""
from collections import Counter
from dataclasses import dataclass
import sqlite3

from . import CollectError
from .change_feeds import _mapping
from .official_review import _canonical
from .plan import identity
from .published_gaps import _duplicates, _inventory_inputs, _published, _sources, _twin


_INPUT_ERRORS = (CollectError, OSError, sqlite3.Error, ValueError, TypeError, AttributeError,
                 KeyError, RecursionError, SystemExit, ImportError)


@dataclass(frozen=True)
class Gap:
    missing: frozenset
    urls: frozenset = frozenset()
    hold: str | None = None

    @property
    def tier(self):
        return 2 - len(self.missing) if self.urls else 2


def load(settings, today, notes):
    """Only explicit mappings can introduce work. Hold collisions without guessing."""
    snapshot = _inventory_inputs.get()
    if snapshot is not None:
        return _gaps(snapshot.mapping, snapshot.rows, snapshot.twin, notes)
    try:
        mapping = _mapping(settings.data_dir)
    except _INPUT_ERRORS:
        notes['published_mapping_invalid'] += 1
        return {}
    if not mapping:
        return {}
    try:
        rows = _published(today, core_only=True)
        twin = _twin(settings) or {}
    except _INPUT_ERRORS:
        rows, twin = {}, None
    return _gaps(mapping, rows, twin, notes)


def _gaps(mapping, rows, twin, notes):
    if twin is None:
        notes['published_inputs_unavailable'] += len(mapping)
        return {key: Gap(frozenset(), hold='published_inputs_unavailable') for key in mapping}
    mapped = {key: slug for key, slug in mapping.items() if slug in rows}
    slugs = Counter(mapped.values())
    duplicate_keys, duplicate_branches = _duplicates(mapped, twin)
    gaps = {}
    for key, slug in mapped.items():
        missing = frozenset(field for field in ('price', 'sunday') if not rows[slug][field + '_verified'])
        if not missing:
            continue
        branch = twin.get(key[1])
        duplicate = slugs[slug] > 1 or key[1] in duplicate_keys or branch in duplicate_branches
        if duplicate:
            notes['published_ambiguous'] += 1
        gaps[key] = Gap(missing, hold='published_ambiguous' if duplicate else None)
    return gaps


def authorize(settings, today, gaps, authorization, venues, notes, *, resolved=None, now=None):
    """Revalidate approvals against all owners before narrowing execution."""
    if not gaps:
        return {}
    inventory = {'authorization': authorization, 'recorded_venues': venues}
    try:
        _, approved, status = _sources(settings, inventory, gaps, today, resolved=resolved, now=now)
    except _INPUT_ERRORS:
        approved, status = {}, 'invalid'
    if status == 'invalid':
        notes['published_review_invalid'] += 1
    result = {}
    for key, gap in gaps.items():
        urls = frozenset(approved.get(key, ())) if not gap.hold else frozenset()
        hold = gap.hold or (None if urls else 'published_unapproved')
        if hold and not gap.hold:
            notes[hold] += 1
        result[key] = Gap(gap.missing, urls, hold)
    return result


def tier(row, gaps):
    gap = gaps.get(identity(row))
    return gap.tier if gap else 2


def allowed(row, url, gaps):
    gap = gaps.get(identity(row))
    return gap is None or bool(gap.urls and _canonical(url) in gap.urls)


def dispatch_jobs(jobs, gaps):
    """Narrow the complete grant inventory to permitted Finder roots."""
    return [job for job in jobs if identity(job) not in gaps or
            (job['source_authorization'] and allowed(job, job['url'], gaps))]
