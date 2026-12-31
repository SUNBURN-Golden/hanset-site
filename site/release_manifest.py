"""Filesystem-only inputs and artifact checks for managed HANSET releases."""

import csv
import hashlib
import ipaddress
import json
import os
import re
import tempfile
import unicodedata
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

CSV_FIELDS = {
    'boxes.csv': ('name', 'confidence', 'price_source_url', 'website', 'cf_listing_url',
                  'address', 'drop_in_price_krw', 'booking_url', 'official_check_date',
                  'cf_official_check', 'cf_official_url', 'hyrox_official_check',
                  'hyrox_official_url', 'last_verified', 'city'),
    'saunas.csv': ('name', 'confidence', 'source_url', 'price_krw', 'website', 'last_verified', 'city'),
    'events.csv': ('name', 'confidence', 'start_date', 'end_date', 'last_verified'),
}
CONTENT = 'site/content/'
PUBLIC_JSON = tuple(CONTENT + name + '.json' for name in (
    'ads', 'venues', 'venues_en', 'events', 'events_en', 'foreigner', 'closed_days', 'closed_month',
)) + ('data/verified/events.json', 'data/verified/creators.json')
PROJECTED_FILES = frozenset(CONTENT + name + '.json' for name in (
    'venues', 'venues_en', 'closed_days',
)) | {'boxes.csv', 'saunas.csv'}
HEX = re.compile(r'[0-9a-f]{64}')
SLUG = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
DECLINED_BRAND = re.compile(r'runport|런포트|버핏|butfitclubhouse', re.I)
PERMANENT = re.compile(r'permanently closed|permanent closure|영구\s*(?:폐업|폐쇄)|폐업', re.I)


class GateError(Exception):
    def __init__(self, gate, reason):
        self.gate, self.reason = gate, reason
        super().__init__(gate, reason)


def canonical(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def atomic_json(path, value):
    atomic_write(path, canonical(value))


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            tmp.replace(path)
            sync_dir(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def data_hash(root):
    files = {}
    for name in PUBLIC_JSON:
        path = root / name
        if path.is_file():
            value = read_json(path)
            if name in (CONTENT + 'venues.json', CONTENT + 'events.json'):
                value = [(key, record) for key, record in value.items() if not key.startswith('_')]
            files[name] = value
    venues = files[CONTENT + 'venues.json']
    for name, fields in CSV_FIELDS.items():
        keys = (dict(files[CONTENT + 'events.json']) if name == 'events.csv' else
                {key for key, row in venues if row['csv'] + '.csv' == name})
        with (root / name).open(encoding='utf-8-sig', newline='') as stream:
            rows = [{field: row.get(field, '') for field in fields}
                    for row in csv.DictReader(stream) if row['name'] in keys]
        files[name] = sorted(rows, key=canonical)
    for pattern in ('pages/*.html', 'articles/*.md'):
        for path in (root / CONTENT).glob(pattern):
            files[path.relative_to(root).as_posix()] = path.read_text(encoding='utf-8')
    return digest(canonical(files))


def iso_date(value):
    try:
        result = date.fromisoformat(value)
        return result if result.isoformat() == value else None
    except (ValueError, TypeError):
        return None


def web_host(value):
    if not isinstance(value, str) or re.search(r'[\s\\\x00-\x1f\x7f<>"{}|^`]', value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme not in ('http', 'https') or not url.hostname or url.username is not None or url.password is not None:
            return None
        if url.port == 0:
            return None
        host = url.hostname.rstrip('.').lower()
        if '%' in host or host == 'localhost' or host.endswith(('.localhost', '.local', '.internal')):
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            if '.' not in host:
                return None
        return host
    except ValueError:
        return None


def consent_registry(path, today):
    """Load versioned, exact branch decisions reviewed by operations."""
    try:
        if (any(entry.is_symlink() for entry in (path, *path.parents))
                or not path.is_file() or path.stat().st_size > 100_000):
            raise ValueError
        registry = read_json(path)
        if set(registry) != {'schema_version', 'venues'} or type(registry['schema_version']) is not int or registry['schema_version'] != 1:
            raise ValueError
        rows = registry['venues']
        if not isinstance(rows, list) or not rows:
            raise ValueError
        identifiers, runport = set(), False
        for row in rows:
            if (set(row) != {'venue_id', 'venue_key', 'slugs', 'names', 'aliases',
                             'official_urls', 'decision', 'decided_on'}
                    or row['decision'] not in ('allowed', 'declined')
                    or not (iso_date(row['decided_on']) or date.max) <= today):
                raise ValueError
            for key in ('venue_id', 'venue_key'):
                if not isinstance(row[key], str) or not identity(row[key]):
                    raise ValueError
            for key in ('slugs', 'names', 'aliases', 'official_urls'):
                values = row[key]
                if not isinstance(values, list) or not all(isinstance(item, str) and identity(item) for item in values):
                    raise ValueError
            if (not row['names'] or not row['slugs'] or not row['official_urls']
                    or not all(SLUG.fullmatch(item) for item in row['slugs'])
                    or not all(web_host(item) for item in row['official_urls'])):
                raise ValueError
            keys = {identity(item) for item in (row['venue_id'], row['venue_key'], *row['slugs'],
                                                  *row['names'], *row['aliases'])}
            # Shared hosts are valid for related branches. A URL path is an
            # identifier only when it names that exact branch.
            keys.update(('url', _official_identity(url)) for url in row['official_urls'])
            if identifiers & keys:
                raise ValueError
            identifiers.update(keys)
            if (row['decision'] == 'declined' and row['decided_on'] == '2026-10-19'
                    and 'runport-mapo' in row['slugs']
                    and any(DECLINED_BRAND.search(identity(item))
                            for item in (*row['names'], *row['aliases']))):
                runport = True
        if not runport:
            raise ValueError
        return rows
    except (AttributeError, KeyError, TypeError, OSError, ValueError, RecursionError):
        raise GateError('consent', 'consent_missing_or_invalid') from None


def _official_identity(url):
    value = urlsplit(url)
    return (web_host(url).removeprefix('www.'), value.path.rstrip('/').casefold(), value.query)


def identity(value):
    return ''.join(c for c in unicodedata.normalize('NFKC', value).casefold() if c.isalnum())


def excluded_venue(registry, names, urls):
    names = {identity(name) for name in names if isinstance(name, str)}
    official = {_official_identity(url) for url in urls if web_host(url)}
    if any(DECLINED_BRAND.search(name) for name in names) or any(DECLINED_BRAND.search(identity(host)) for host, _, _ in official):
        return True
    for row in registry:
        if row['decision'] != 'declined':
            continue
        aliases = [row['venue_id'], row['venue_key'], *row['names'], *row['aliases'], *row['slugs']]
        rejected = {_official_identity(url) for url in row['official_urls']}
        if names.intersection(map(identity, aliases)) or official & rejected:
            return True
        if any(host == other and (not path or old_path == path or old_path.startswith(path + '/'))
               and (not query or query == old_query)
               for other, old_path, old_query in official for host, path, query in rejected):
            return True
    return False


def allowed_official_identities(registry):
    """{slug: {(host, path, query), ...}} for positive operator consent rows."""
    result = {}
    for row in registry:
        if row['decision'] != 'allowed':
            continue
        identities = {_official_identity(url) for url in row['official_urls']}
        for slug in row['slugs']:
            result.setdefault(slug, set()).update(identities)
    return result


def consent_approves(registry, slug, url):
    """Exact branch/URL consent. Mirror excluded_venue, never a count."""
    candidate = _official_identity(url) if web_host(url) else None
    if candidate is None:
        return False
    for row in registry:
        if row['decision'] != 'allowed' or slug not in row['slugs']:
            continue
        for allowed_url in row['official_urls']:
            host, path, query = _official_identity(allowed_url)
            if (host == candidate[0]
                    and (not path or path == candidate[1] or candidate[1].startswith(path + '/'))
                    and (not query or query == candidate[2])):
                return True
    return False


def permanent_closure(text):
    return isinstance(text, str) and bool(PERMANENT.fullmatch(text.strip().rstrip('.')))


def closure_slugs_from_records(records, today):
    # An exact, open-ended, officially dated permanent closure can explain a removal.
    return {slug for slug, row in records.items()
            if isinstance(row, dict) and permanent_closure(row.get('closed')) and row.get('until') in (None, '')
            and row.get('source') in ('Official page', 'Official closure notice', 'Official notice', 'Official Instagram')
            and web_host(row.get('url')) and (checked := iso_date(row.get('checked'))) and checked <= today}


def artifact_manifest(dist, applied_data_sha256):
    artifacts = {}
    if dist.is_dir() and not dist.is_symlink():
        for path in sorted(dist.rglob('*')):
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise GateError('sanity', 'invalid_artifact')
            if path.is_file():
                with path.open('rb') as stream:
                    artifacts[path.relative_to(dist).as_posix()] = {
                        'sha256': hashlib.file_digest(stream, 'sha256').hexdigest(),
                        'bytes': os.fstat(stream.fileno()).st_size,
                    }
    return manifest_for(artifacts, applied_data_sha256)


def manifest_for(artifacts, applied_data_sha256):
    pages = {name: item['sha256'] for name, item in artifacts.items()
             if name.endswith('.html') and not name.startswith('assets/')}
    venues = sorted(match[1] for name in pages if (match := re.fullmatch(r'finder/([a-z0-9-]+)/index\.html', name)))
    return {'schema_version': 1, 'applied_data_sha256': applied_data_sha256,
            'pages': pages, 'page_count': len(pages), 'venue_slugs': venues, 'venue_count': len(venues),
            'total_bytes': sum(item['bytes'] for item in artifacts.values()), 'artifacts': artifacts}


def require_home(manifest):
    if not manifest['artifacts'].get('index.html', {}).get('bytes'):
        raise GateError('sanity', 'empty_build')


def validate_manifest(manifest):
    try:
        artifacts = manifest['artifacts']
        data = manifest['applied_data_sha256']
        if (data is not None and not HEX.fullmatch(data)) or not isinstance(artifacts, dict):
            raise ValueError
        for name, item in artifacts.items():
            part = PurePosixPath(name)
            if (part.is_absolute() or '..' in part.parts or part.as_posix() != name or name == '.'
                    or not isinstance(item, dict) or set(item) != {'sha256', 'bytes'}
                    or not HEX.fullmatch(item['sha256']) or type(item['bytes']) is not int or item['bytes'] < 0):
                raise ValueError
        if canonical(manifest_for(artifacts, data)) != canonical(manifest):
            raise ValueError
        require_home(manifest)
        return manifest
    except (OSError, ValueError, KeyError, TypeError, GateError, RecursionError):
        raise GateError('baseline', 'missing_or_corrupt') from None


def read_manifest(path):
    try:
        return validate_manifest(read_json(path))
    except (OSError, ValueError, TypeError, RecursionError):
        raise GateError('baseline', 'missing_or_corrupt') from None


def sanity(previous, candidate, closed):
    require_home(candidate)
    drop = previous['page_count'] - candidate['page_count']
    if drop * 100 > previous['page_count'] * 5 or drop > 20:
        raise GateError('sanity', 'page_count_drop')
    if set(previous['venue_slugs']) - set(candidate['venue_slugs']) - closed:
        raise GateError('sanity', 'venue_removed_without_closure')
    if candidate['total_bytes'] * 2 < previous['total_bytes']:
        raise GateError('sanity', 'size_drop')


# ---------------------------------------------------------------------------
# Date-driven public-difference mirror (advisory). Filesystem-only; the builder
# is never imported at runtime. These predicates mirror the builder's *simple*
# date checks verbatim and are drift-pinned by tests/test_release_instrument.py.
STALE_DAYS = 90
RUN_DISPOSITIONS = frozenset({
    'deployed', 'no_change', 'already_running', 'gate_failed', 'upload_failed',
    'publication_revoked', 'confirmed_recovery_required', 'upload_uncertain',
})
RUN_STAGE_STATUS = ('ok', 'failed', 'skipped')
RUN_UPLOAD_STATUS = ('confirmed', 'failed', 'uncertain', 'skipped')
HEX32 = re.compile(r'[0-9a-f]{32}')
HEX40 = re.compile(r'[0-9a-f]{40}')
PYVER = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+')
KST_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
EXTERNAL_KEYS = frozenset({
    'schema_version', 'release_id', 'manifest_sha256', 'environment', 'pytest',
    'build', 'leak_check', 'upload', 'lock_wait_ms',
})
SEASON_KEYS = frozenset({'change_date', 'slug', 'reason', 'key'})


def parse_evidence_date(value):
    """Mirror of build_site.parse_evidence_date: yearless dates stay unknown."""
    if not isinstance(value, str):
        return None
    try:
        if re.fullmatch(r'[0-9]{4}([-.])[0-9]{2}\1[0-9]{2}', value):
            return date.fromisoformat(value.replace('.', '-'))
        for fmt in ('%b %d, %Y', '%B %d, %Y', '%b %d %Y', '%B %d %Y'):
            try:
                return datetime.strptime(value, fmt).date()
            except ValueError:
                pass
    except ValueError:
        pass
    return None


def is_outdated(checked_on, today):
    """Mirror of build_site.is_outdated."""
    return checked_on is not None and (today - checked_on).days > STALE_DAYS


def closure_flip_count(closed_days, previous_date, current_date):
    """Closures whose `until` moves from shown to hidden in [previous, current)."""
    count = 0
    for key, entry in (closed_days or {}).items():
        if key.startswith('_') or not isinstance(entry, dict):
            continue
        until = parse_evidence_date(entry.get('until'))
        if until is not None and previous_date <= until < current_date:
            count += 1
    return count


def stale_flip_count(checked_dates, previous_date, current_date):
    """Dates crossing the strict >90-day boundary: not outdated at previous, outdated at current."""
    count = 0
    for value in checked_dates:
        if not isinstance(value, date):
            continue
        if ((previous_date - value).days <= STALE_DAYS
                and (current_date - value).days > STALE_DAYS):
            count += 1
    return count


def event_expiry_count(ends, previous_date, current_date):
    """Events whose end falls in [previous_date, current_date) (half-open)."""
    return sum(1 for end in ends if isinstance(end, date)
               and previous_date <= end < current_date)


def _read_json_optional(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError, RecursionError):
        return {}


def _csv_checked_dates(root):
    values = []
    for name in ('saunas.csv', 'boxes.csv'):
        path = root / name
        if not path.is_file():
            continue
        try:
            with path.open(encoding='utf-8-sig', newline='') as stream:
                for row in csv.DictReader(stream):
                    parsed = parse_evidence_date(row.get('last_verified', ''))
                    if parsed is not None:
                        values.append(parsed)
        except (OSError, ValueError, csv.Error):
            continue
    return values


def _fact_stale_flip_count(root, closed_days, previous_date, current_date):
    checked = _csv_checked_dates(root)
    for key, entry in (closed_days or {}).items():
        if key.startswith('_') or not isinstance(entry, dict):
            continue
        parsed = parse_evidence_date(entry.get('checked'))
        if parsed is not None:
            checked.append(parsed)
    return stale_flip_count(checked, previous_date, current_date)


def _event_end_dates(root):
    ends = []
    curated = _read_json_optional(root / 'site/content/events.json')
    if isinstance(curated, dict):
        names = {name for name, entry in curated.items()
                 if not name.startswith('_') and isinstance(entry, dict)}
        path = root / 'events.csv'
        if names and path.is_file():
            try:
                with path.open(encoding='utf-8-sig', newline='') as stream:
                    for row in csv.DictReader(stream):
                        if row.get('name') in names:
                            parsed = parse_evidence_date(row.get('end_date', ''))
                            if parsed is not None:
                                ends.append(parsed)
            except (OSError, ValueError, csv.Error):
                pass
    verified = _read_json_optional(root / 'data/verified/events.json')
    if isinstance(verified, dict) and isinstance(verified.get('events'), list):
        for row in verified['events']:
            if not isinstance(row, dict) or not isinstance(row.get('end'), str):
                continue
            if KST_DATE.fullmatch(row['end']):
                ends.append(date.fromisoformat(row['end']))
    return ends


def _closed_month_rolled(root, previous_date):
    data = _read_json_optional(root / 'site/content/closed_month.json')
    if not isinstance(data, dict):
        return False
    month = data.get('month')
    if not data.get('items') or not isinstance(month, str):
        return False
    return month != previous_date.strftime('%Y-%m')


def date_effects(root, today, previous_date):
    """Advisory, date-only public differences. Never changes the skip decision."""
    current = today if isinstance(today, date) else None
    previous = previous_date if isinstance(previous_date, date) else None
    effects = {
        'previous_date': previous.isoformat() if previous else None,
        'current_date': current.isoformat() if current else None,
        'date_changed': previous is not None and current is not None and previous != current,
        'closed_days_flipped': 0,
        'closed_month_rolled': False,
        'facts_crossed_90d': 0,
        'events_expired': 0,
        'season_known': False,
        'season_boundaries': None,
    }
    if previous is None or current is None:
        return effects
    closed_days = _read_json_optional(root / 'site/content/closed_days.json')
    effects['closed_days_flipped'] = closure_flip_count(closed_days, previous, current)
    effects['facts_crossed_90d'] = _fact_stale_flip_count(root, closed_days, previous, current)
    effects['events_expired'] = event_expiry_count(_event_end_dates(root), previous, current)
    effects['closed_month_rolled'] = _closed_month_rolled(root, previous)
    return effects


# ---------------------------------------------------------------------------
# Run-record and external-report validation (read-only, never raises to the
# publish path; record_run swallows validation failures).
def _reject_secret_strings(value):
    if isinstance(value, str):
        if any(ord(c) < 0x20 or ord(c) == 0x7f for c in value) or '@' in value:
            raise ValueError
    elif isinstance(value, dict):
        for item in value.values():
            _reject_secret_strings(item)
    elif isinstance(value, list):
        for item in value:
            _reject_secret_strings(item)


def _validate_date_effects(value):
    if not isinstance(value, dict) or set(value) != {
            'previous_date', 'current_date', 'date_changed', 'closed_days_flipped',
            'closed_month_rolled', 'facts_crossed_90d', 'events_expired',
            'season_known', 'season_boundaries'}:
        raise ValueError
    if not (value.get('previous_date') is None
            or (isinstance(value['previous_date'], str) and KST_DATE.fullmatch(value['previous_date']))):
        raise ValueError
    if not isinstance(value.get('current_date'), str) or not KST_DATE.fullmatch(value['current_date']):
        raise ValueError
    if type(value.get('date_changed')) is not bool or type(value.get('closed_month_rolled')) is not bool:
        raise ValueError
    if type(value.get('season_known')) is not bool:
        raise ValueError
    for key in ('closed_days_flipped', 'facts_crossed_90d', 'events_expired'):
        if type(value.get(key)) is not int:
            raise ValueError
    boundaries = value.get('season_boundaries')
    if boundaries is not None:
        if not isinstance(boundaries, list):
            raise ValueError
        for entry in boundaries:
            if (not isinstance(entry, dict) or set(entry) != SEASON_KEYS
                    or not isinstance(entry.get('change_date'), str)
                    or not KST_DATE.fullmatch(entry['change_date'])
                    or not all(isinstance(entry.get(key), str) for key in ('slug', 'reason', 'key'))):
                raise ValueError


def _validate_stages(stages):
    if not isinstance(stages, dict) or set(stages) != {'build', 'pytest', 'seal', 'upload', 'wait'}:
        raise ValueError
    build = stages['build']
    if (not isinstance(build, dict) or set(build) != {'status', 'elapsed_ms', 'leak_check'}
            or build.get('status') not in RUN_STAGE_STATUS or type(build.get('elapsed_ms')) is not int
            or build.get('leak_check') not in ('ok', 'failed', None)):
        raise ValueError
    pytest = stages['pytest']
    if (not isinstance(pytest, dict)
            or set(pytest) != {'status', 'elapsed_ms', 'scope', 'collected', 'passed', 'failed', 'skipped'}
            or pytest.get('status') not in RUN_STAGE_STATUS or type(pytest.get('elapsed_ms')) is not int
            or pytest.get('scope') != 'tests'
            or not all(isinstance(pytest.get(key), (int, type(None)))
                       for key in ('collected', 'passed', 'failed', 'skipped'))):
        raise ValueError
    seal = stages['seal']
    if (not isinstance(seal, dict) or set(seal) != {'status', 'elapsed_ms', 'reason'}
            or seal.get('status') not in RUN_STAGE_STATUS or type(seal.get('elapsed_ms')) is not int
            or seal.get('reason') not in (None, 'leak', 'release_shape', 'sanity')):
        raise ValueError
    upload = stages['upload']
    if (not isinstance(upload, dict)
            or set(upload) != {'status', 'elapsed_ms', 'deploy_exit', 'marker', 'retries'}
            or upload.get('status') not in RUN_UPLOAD_STATUS or type(upload.get('elapsed_ms')) is not int
            or not (upload.get('deploy_exit') is None or type(upload['deploy_exit']) is int)
            or upload.get('marker') not in (None, 'pre_upload', 'confirmed', 'uncertain')
            or type(upload.get('retries')) is not int):
        raise ValueError
    wait = stages['wait']
    wait_keys = {'lock_hold_ms', 'daemon_hold_ms', 'backup_ms', 'db_ms', 'checkout_verify_ms', 'hold_ms', 'total_ms'}
    if (not isinstance(wait, dict) or set(wait) != wait_keys
            or not all(type(wait.get(key)) is int and wait[key] >= 0 for key in wait_keys)):
        raise ValueError


def _validate_lock_contention(value):
    if not isinstance(value, dict) or set(value) != {'at', 'waited_ms', 'lock', 'note'}:
        raise ValueError
    if not isinstance(value.get('at'), str) or type(value.get('waited_ms')) is not int:
        raise ValueError
    if value.get('lock') not in ('deploy.lock', 'daemon.lock') or value.get('note') != 'nonblocking_flock':
        raise ValueError


def validate_external_report(value, binding=None):
    """Validate an external deploy report. `binding` None = shape-only."""
    try:
        _reject_secret_strings(value)
        if type(value.get('schema_version')) is not int or value['schema_version'] != 1:
            raise ValueError
        if set(value) != EXTERNAL_KEYS:
            raise ValueError
        release_id, manifest_sha = value.get('release_id'), value.get('manifest_sha256')
        if (not isinstance(release_id, str) or not HEX.fullmatch(release_id)
                or not isinstance(manifest_sha, str) or not HEX.fullmatch(manifest_sha)):
            raise ValueError
        if binding is not None and (release_id != binding.get('release_id')
                                    or manifest_sha != binding.get('manifest_sha256')):
            raise ValueError
        environment = value.get('environment')
        if (not isinstance(environment, dict) or set(environment) != {'publisher', 'python'}
                or not (environment.get('publisher') is None or isinstance(environment['publisher'], str))
                or not isinstance(environment.get('python'), str) or not PYVER.fullmatch(environment['python'])):
            raise ValueError
        pytest = value.get('pytest')
        if (not isinstance(pytest, dict)
                or set(pytest) != {'calls', 'scope', 'collected', 'passed', 'failed', 'skipped', 'elapsed_ms'}
                or type(pytest.get('calls')) is not int or not isinstance(pytest.get('scope'), str)
                or type(pytest.get('elapsed_ms')) is not int
                or not all(isinstance(pytest.get(key), (int, type(None)))
                           for key in ('collected', 'passed', 'failed', 'skipped'))):
            raise ValueError
        build = value.get('build')
        if (not isinstance(build, dict) or set(build) != {'elapsed_ms'}
                or type(build.get('elapsed_ms')) is not int):
            raise ValueError
        leak_check = value.get('leak_check')
        if (not isinstance(leak_check, dict) or set(leak_check) != {'status', 'elapsed_ms'}
                or leak_check.get('status') not in ('ok', 'failed')
                or type(leak_check.get('elapsed_ms')) is not int):
            raise ValueError
        upload = value.get('upload')
        if (not isinstance(upload, dict) or set(upload) != {'status', 'elapsed_ms'}
                or upload.get('status') not in ('ok', 'failed') or type(upload.get('elapsed_ms')) is not int):
            raise ValueError
        if type(value.get('lock_wait_ms')) is not int:
            raise ValueError
        if len(canonical(value)) > 8192:
            raise ValueError
        return value
    except (KeyError, TypeError, ValueError, AttributeError):
        raise GateError('run', 'external_report_invalid') from None


def validate_run(record):
    try:
        if type(record.get('schema_version')) is not int or record['schema_version'] != 1:
            raise ValueError
        if record.get('disposition') not in RUN_DISPOSITIONS:
            raise ValueError
        if record.get('reason') not in (None, 'no_candidates', 'input_unchanged'):
            raise ValueError
        for key in ('release_id', 'previous_id', 'snapshot_id', 'applied_data_sha256'):
            value = record.get(key)
            if value is not None and not (isinstance(value, str) and HEX.fullmatch(value)):
                raise ValueError
        attempt_id = record.get('attempt_id')
        if attempt_id is not None and not (isinstance(attempt_id, str) and HEX32.fullmatch(attempt_id)):
            raise ValueError
        commit = record.get('commit')
        if commit is not None and not (isinstance(commit, str) and HEX40.fullmatch(commit)):
            raise ValueError
        if not isinstance(record.get('kst_date'), str) or not KST_DATE.fullmatch(record['kst_date']):
            raise ValueError
        env_version = record.get('environment_version')
        if (not isinstance(env_version, dict) or set(env_version) != {'publisher', 'python'}
                or not isinstance(env_version.get('publisher'), str)
                or not (env_version.get('python') is None
                        or (isinstance(env_version['python'], str) and PYVER.fullmatch(env_version['python'])))):
            raise ValueError
        request_ids, change_ids = record.get('request_ids'), record.get('change_ids')
        if (not isinstance(request_ids, list) or not isinstance(change_ids, list)
                or not all(isinstance(item, str) and HEX.fullmatch(item) for item in request_ids + change_ids)):
            raise ValueError
        result = record.get('result')
        if result is not None:
            if (not isinstance(result, dict)
                    or set(result) != {'manifest_sha256', 'page_count', 'venue_count', 'total_bytes'}
                    or not isinstance(result['manifest_sha256'], str) or not HEX.fullmatch(result['manifest_sha256'])
                    or type(result['page_count']) is not int or type(result['venue_count']) is not int
                    or type(result['total_bytes']) is not int):
                raise ValueError
        _validate_stages(record.get('stages'))
        date_effects = record.get('date_effects')
        if date_effects is not None:
            _validate_date_effects(date_effects)
        lock_contention = record.get('lock_contention')
        if lock_contention is not None:
            _validate_lock_contention(lock_contention)
        external = record.get('external')
        if external is not None:
            validate_external_report(external, None)
        return record
    except (KeyError, TypeError, ValueError, AttributeError):
        raise GateError('run', 'run_record_invalid') from None
