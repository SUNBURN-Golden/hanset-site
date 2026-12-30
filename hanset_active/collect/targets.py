"""Collector URL scope, official authorization, and frozen seed targets."""
import json
import re
from urllib.parse import urlsplit, unquote, parse_qsl
from uuid import NAMESPACE_URL, uuid5

from hanset_active.config import load_profile
from hanset_active.db import deterministic_id
from hanset_active.util.urls import is_collect_denied, is_excluded, literal_private, registrable_domain
from hanset_active.venues import is_article_title, normalize_name, seed_target_identity

from . import CollectError
from .config import MAX_TARGETS, domain_allowed, official_domains, official_site, scope_allowed
from .safety import venue_identity_safe

_TAVILY_REASON = re.compile(r'tavily_[a-z_]{1,40}')
LINK_IDENTITY = 'escaped_path'


def canonical_requested_url(url, *, testing=False, identity_mode=None, max_length=500, historical=False):
    """Reject unsafe identities before canonicalization; never repair redactions."""
    from .ground import secrets
    from .safety import evidence_rejection
    from hanset_active.util.pii import strip_pii
    from hanset_active.util.urls import canonicalize
    if not isinstance(url, str) or len(url) > max_length:
        raise ValueError('unsafe_url')
    decoded = unquote(url)
    credential_keys = {'password', 'passwd', 'pwd', 'key', 'api_key', 'apikey', 'access_token',
                       'token', 'auth', 'authorization', 'cookie', 'session', 'sid', 'secret',
                       'signature', 'sig', 'servicekey', 'service_key'}
    if (not _https_or_test(url, testing=testing, historical=historical) or strip_pii(decoded) != decoded
            or any(key.casefold() in credential_keys for key, _ in parse_qsl(urlsplit(decoded).query))
            or re.search(r'\[(?:token|phone|email|redacted[^\]]*)\]', decoded, re.I)
            or evidence_rejection(decoded, secrets())):
        raise ValueError('unsafe_url')
    if identity_mode == LINK_IDENTITY:
        parts = urlsplit(canonicalize(url, preserve_path=True))
        path = re.sub(r'%[0-9a-fA-F]{2}', lambda m: m[0].upper(), parts.path.rstrip('/'))
        return parts._replace(path=path).geturl()
    return canonicalize(url)


def target_fingerprint(target, *, historical=False):
    from .normalize import stable_json
    from .store import digest
    return digest(stable_json({
        'venue_id': target['venue_id'], 'venue_key': target['venue_key'],
        'official_urls': sorted(canonical_requested_url(url, testing=target.get('_testing', False), historical=historical)
                                for url in target.get('official_urls', target['urls'])),
        'official_domains': sorted(target['domains']),
    }))


def source_authorization(target, requested_url, final_url=None, *, testing=False):
    """Only an exact enabled official URL, never a domain-only search lead."""
    try:
        requested = canonical_requested_url(requested_url, testing=testing)
        final = canonical_requested_url(final_url or requested_url, testing=testing)
        urls = {canonical_requested_url(url, testing=testing)
                for url in target.get('official_urls', target['urls'])}
        if (target.get('policy_incomplete') or target.get('manual_identity_ambiguous')
                or requested not in urls or not domain_allowed(requested, target['domains'])
                or not domain_allowed(final, target['domains'])
                or registrable_domain(requested) != registrable_domain(final)
                or not official_site(requested, directories=target.get('directory_domains', ()))
                or not official_site(final, directories=target.get('directory_domains', ()))
                or not branch_destination(target, requested, final)):
            return None
        return {'source_identity': requested, 'requested_url': requested, 'final_url': final,
                'target_fingerprint': target_fingerprint({**target, '_testing': testing})}
    except (ValueError, TypeError, KeyError):
        return None


def branch_destination(target, requested, final):
    """Never transfer a property grant to an unverified path on a shared domain."""
    return (requested == final or registrable_domain(requested) not in target.get('shared_domains', ())
            or final in target.get('branch_urls', ()))


def _https_or_test(url, *, testing, historical=False):
    parsed = urlsplit(url)
    loopback = parsed.hostname in ('127.0.0.1', '::1', 'localhost')
    if parsed.scheme == 'https':
        allowed_scheme = True
    elif testing and parsed.scheme == 'http' and loopback:
        allowed_scheme = True
    else:
        allowed_scheme = False
    if not allowed_scheme or parsed.username is not None or parsed.password is not None:
        return False
    if literal_private(url) and not (testing and loopback):
        return False
    if historical:
        return True
    return not is_collect_denied(url)


def parse_targets(path, *, testing, disabled=None, historical=False):
    from .ground import in_offline_diagnostics

    try:
        from .promotion_policy import _policy_object
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4_000_000:
            raise ValueError
        data = json.loads(path.read_bytes().decode(), object_pairs_hook=_policy_object)
        if (type(data.get('schema_version')) is not int or data.get('schema_version') != 1
                or not isinstance(data.get('targets'), list)):
            raise ValueError
    except (OSError, UnicodeError, ValueError, TypeError, AttributeError, RecursionError, CollectError):
        raise CollectError('targets_invalid') from None
    targets = []
    for entry in data['targets']:
        if not isinstance(entry, dict) or type(entry.get('enabled', True)) is not bool:
            raise CollectError('targets_invalid')
        if not entry.get('enabled', True):
            # Disabled rows have always been skipped before strict validation.
            if disabled is not None and all(isinstance(entry.get(k), str) and
                                            0 < len(entry[k]) <= 200
                                            for k in ('venue_id', 'venue_key')):
                disabled.append({k: entry[k] for k in ('venue_id', 'venue_key')})
            continue
        try:
            if not all(isinstance(entry.get(key), str) and entry[key] and len(entry[key]) <= 200 for key in ('venue_id', 'venue_key', 'name')):
                raise ValueError
            if is_excluded(entry['name'], entry['venue_key']):
                raise ValueError
            if 'official_domains' in entry and not isinstance(entry['official_domains'], list):
                raise ValueError
            urls = entry.get('official_urls', [])
            if not isinstance(urls, list) or not all(isinstance(url, str) and len(url) <= 500 for url in urls):
                raise ValueError
            unique = {}
            for url in urls:
                unique.setdefault(canonical_requested_url(url, testing=testing, historical=True), url)
            urls = list(unique.values())
            from ..util.source_policy import normalized_host
            raw_domains = entry.get('official_domains', ())
            if any(not isinstance(d, str) or not normalized_host(d) or ':' in d or '/' in d for d in raw_domains):
                raise ValueError
            domains = {normalized_host(d) for d in raw_domains} or {registrable_domain(url) for url in urls}
            if any(registrable_domain(url) not in domains for url in urls):
                raise ValueError
            spec = entry.get('tavily')
            if spec is not None:
                if not isinstance(spec, dict) or set(spec) != {'venue_id', 'field'}:
                    raise ValueError
                if not all(isinstance(spec[key], str) and spec[key] and len(spec[key]) <= 200 for key in spec):
                    raise ValueError
            if not urls and not spec:
                raise ValueError
            if not historical:
                urls = [u for u in urls if not is_collect_denied(u) and official_site(u)]
                domains = {d for d in domains if official_site('https://' + d)}
                if not urls and (entry.get('official_urls') or entry.get('official_domains') and not domains):
                    continue
        except (TypeError, ValueError, KeyError):
            raise CollectError('targets_invalid') from None
        targets.append({
            'venue_id': entry['venue_id'],
            'venue_key': entry['venue_key'],
            'name': entry['name'],
            'urls': urls,
            'official_urls': list(urls),
            'domains': domains,
            'scope_domains': set(domains),
            'tavily': spec,
        })
        # Only offline policy review needs to distinguish explicit domain
        # records from inferred ones. Never change a scheduled target.
        if in_offline_diagnostics():
            if entry.get('official_domains'):
                targets[-1]['declared_domains'] = set(domains)
            targets[-1]['review_inputs'] = {}
            for raw in entry.get('official_urls', ()):
                if not historical and (is_collect_denied(raw) or not official_site(raw)):
                    continue
                source = canonical_requested_url(raw, testing=testing, historical=historical)
                targets[-1]['review_inputs'].setdefault(source, set()).add((entry['name'], raw))
    return targets


def _recorded_domains(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return set()
    if not isinstance(value, list):
        return set()
    # These are domain records, not guessed URLs or paths. Reject malformed
    # records before constructing a root URL; canonical URL checks run later.
    return {registrable_domain(d) for d in value if isinstance(d, str)
            and re.fullmatch(r'[A-Za-z0-9.-]{1,253}', d)}


def ownership_index(venues, aliases, directories=()):
    """Index recorded venue identity and domain ownership."""
    from collections import defaultdict
    names, domains, resolution_domains, by_id = defaultdict(set), {}, {}, {}
    for venue in venues:
        vid = venue['venue_id']
        by_id[vid] = venue
        for name in (venue.get('name'), venue.get('name_ko')):
            if name and normalize_name(name):
                names[normalize_name(name)].add(vid)
        domains[vid] = {domain for domain in _recorded_domains(venue.get('domains'))
                        if official_site('https://' + domain, directories=directories)}
        resolution_domains[vid] = set(domains[vid])
        if venue.get('website') and official_site(venue['website'], directories=directories):
            try:
                resolution_domains[vid].add(registrable_domain(venue['website']))
            except (ValueError, TypeError):
                pass
    for alias in aliases:
        if alias['venue_id'] in by_id and alias['normalized_name']:
            names[alias['normalized_name']].add(alias['venue_id'])
    return by_id, names, domains, resolution_domains


def resolve_identity(target, ownership):
    """Exact identity first, otherwise the union of exact names and domains."""
    by_id, names, _, domains = ownership
    exact = by_id.get(target['venue_id'])
    if exact and exact['venue_key'] == target['venue_key']:
        return target, None
    matches = set()
    for name in (target.get('name'), target['venue_key']):
        if name:
            matches.update(names.get(normalize_name(name), ()))
    requested = {registrable_domain(d) for d in target.get('domains', ())}
    requested.update(registrable_domain(u) for u in target.get('urls', ()))
    for vid, owned in domains.items():
        if requested & owned:
            matches.add(vid)
    if len(matches) == 1:
        venue = by_id[next(iter(matches))]
        return {**target, 'venue_id': venue['venue_id'], 'venue_key': venue['venue_key']}, None
    return target, 'manual_identity_ambiguous' if matches else 'manual_identity_unmatched'


def _canonical_public_url(url, *, testing=False):
    canonical = canonical_requested_url(url, testing=testing)
    host = urlsplit(canonical).hostname
    if re.search(r'[^a-z0-9.:-]', host):
        raise ValueError('unsafe_url')
    return canonical


def fetch_url_allowed(url, scope_domains, *, testing=False):
    """Validate the URL and check the fetch scope before contacting a destination."""
    try:
        return scope_allowed(_canonical_public_url(url, testing=testing), scope_domains)
    except (ValueError, TypeError, UnicodeError):
        return False


def _add_seed_urls(target, seeds, *, manual=False, testing=False):
    known = {canonical_requested_url(url, testing=testing) for url in target['urls']}
    for seed in seeds:
        official = set(seed['official_urls'])
        for url in seed['urls']:
            canonical = canonical_requested_url(url, testing=testing)
            if canonical in known or (manual and url in official):
                continue
            known.add(canonical)
            domain = registrable_domain(url)
            target['urls'].append(url)
            target['scope_domains'].add(domain)
            target.setdefault('seed_urls', set()).add(url)
            if url in seed.get('discovery_urls', ()):
                target.setdefault('discovery_urls', set()).add(url)
            if url in official and domain in target['domains']:
                target['official_urls'].append(url)


def _derive_urls(website, domains, notes, *, seed_name=None):
    profile = load_profile()
    urls, official, approved = [], [], set()
    excluded_seed = seed_name is not None and is_excluded(seed_name, website)
    candidates = ([website] if website else []) + ['https://' + d + '/' for d in sorted(domains)]
    if website.lower().startswith('http://'):
        notes['derived_http_only'] += 1
    for url in candidates:
        if url.lower().startswith('http://'):
            continue
        try:
            canonical = _canonical_public_url(url)
            first_party = not (excluded_seed or is_excluded(canonical)) and official_site(canonical, profile=profile)
            if not first_party and seed_name is None:
                raise ValueError('unapproved_domain')
        except (ValueError, TypeError, UnicodeError):
            notes['derived_domain_denied'] += 1
            continue
        if canonical not in urls:
            urls.append(canonical)
            if first_party:
                official.append(canonical)
                approved.add(registrable_domain(canonical))
    return urls, official, approved


def derive_target(venue, domains, notes, *, seeds=()):
    """No discovery or HTTP upgrade; roots require independently owned domains."""
    urls, official, approved = _derive_urls(venue.get('website') or '', domains, notes)
    approved.update(domain for seed in seeds for domain in seed['domains'])
    target = {'venue_id': venue['venue_id'], 'venue_key': venue['venue_key'],
              'name': venue.get('name') or venue['venue_key'], 'urls': urls,
              'official_urls': official, 'domains': approved, 'scope_domains': set(approved),
              'tavily': None}
    _add_seed_urls(target, seeds)
    return target if urls else None


def derive_seed_targets(seeds, seed_domains, ownership, notes, *, recorded_official_urls):
    from collections import defaultdict

    by_id, names, _, _ = ownership
    frozen_domains = {row['domain'] for row in seed_domains}
    grouped = defaultdict(list)
    closed_notes = defaultdict(int)
    for seed in seeds:
        name, website, domain = seed['name'] or '', seed['website'] or '', seed['domain'] or ''
        norm = normalize_name(name)
        if not norm or is_article_title(name):
            continue
        matches = () if is_excluded(name, website, domain) else names.get(norm, ())
        if len(matches) > 1:
            continue
        venue = by_id[next(iter(matches))] if matches else None
        if venue and (is_article_title(venue['name']) or is_excluded(venue['name'], venue['venue_key'])):
            continue
        # A website copied into seed_domains cannot turn HTTP into HTTPS.
        roots = {domain} if (not website and domain in frozen_domains
                             and _recorded_domains([domain])) else set()
        closed = venue is not None and venue['state'] == 'closed'
        urls, official, approved = _derive_urls(website, roots, closed_notes if closed else notes,
                                                seed_name=name)
        if venue and official:
            recorded_official_urls[venue['venue_id'], venue['venue_key']].update(official)
        if closed or not urls:
            continue
        if venue:
            venue_id, venue_key, name = venue['venue_id'], venue['venue_key'], venue['name']
        else:
            domain = registrable_domain(urls[0])
            venue_id = venue_key = seed_target_identity(norm, domain)
        target = {'venue_id': venue_id, 'venue_key': venue_key, 'name': name,
                  'urls': urls, 'official_urls': official, 'domains': approved,
                  'scope_domains': {registrable_domain(url) for url in urls},
                  'tavily': None, 'seed_urls': set(urls)}
        grouped[venue_id, venue_key].append(target)
    targets = []
    for first, *remaining in grouped.values():
        first['domains'].update(domain for seed in remaining for domain in seed['domains'])
        _add_seed_urls(first, remaining)
        targets.append(first)
    return targets


def merge_targets(manual, derived, disabled, ownership, notes, *, seeds=(), promoted=(), testing=False, complete=False):
    """Manual authorization wins; capacity is filled in the supplied local order."""
    def ident(t):
        return t['venue_id'], t['venue_key']

    effective, manual_urls, manual_names = {}, {}, {}
    for target in manual:
        names = {normalize_name(target[name]) for name in ('name', 'venue_key')}
        target, reason = resolve_identity(target, ownership)
        if reason:
            notes[reason] += 1
        key = ident(target)
        for name in names | {normalize_name(target['venue_key'])}:
            manual_names.setdefault(name, set()).add(key)
        if key not in effective:
            effective[key] = {**target, 'urls': [], 'official_urls': [],
                              'domains': set(), 'scope_domains': set(), 'tavily_specs': []}
            manual_urls[key] = set()
        base = effective[key]
        if reason == 'manual_identity_ambiguous':
            base['manual_identity_ambiguous'] = True
        # Multiple manual rows may explicitly approve different domains. Only
        # manual input may extend this set, never a derived candidate.
        base['domains'].update(target['domains'])
        if target.get('declared_domains'):
            base.setdefault('declared_domains', set()).update(target['declared_domains'])
        base['scope_domains'].update(target['domains'])
        if base['tavily'] is None:
            base['tavily'] = target['tavily']
        if target['tavily']:
            grant = target['tavily'], frozenset(target['domains'])
            if grant not in base['tavily_specs']:
                base['tavily_specs'].append(grant)
        for url in target['urls']:
            canonical = canonical_requested_url(url, testing=testing)
            # Offline review must check every alias even after grants are merged.
            if 'review_inputs' in target:
                base['review_inputs'].setdefault(canonical, set()).update(target['review_inputs'][canonical])
            if canonical not in manual_urls[key] and domain_allowed(url, base['domains']):
                base['urls'].append(url)
                base['official_urls'].append(url)
                manual_urls[key].add(canonical)
    manual_keys = set(effective)
    suppressed = {ident(resolve_identity(t, ownership)[0]) for t in disabled}
    for target in derived:
        key = ident(target)
        if key in effective:
            base = effective[key]
            for url in target['urls']:
                if url in target.get('seed_urls', ()) or not domain_allowed(url, base['domains']):
                    notes['derived_domain_denied'] += 1
                elif (canonical := canonical_requested_url(url)) not in manual_urls[key]:
                    base['urls'].append(url)
                    base['official_urls'].append(url)
                    manual_urls[key].add(canonical)
        elif key in suppressed:
            notes['derived_suppressed'] += 1
        elif not complete and len(effective) >= MAX_TARGETS:
            notes['derived_truncated'] += 1
        else:
            effective[key] = target
    gap_keys = {ident(t) for t in derived}
    disabled_names = {normalize_name(t['venue_key']) for t in disabled}
    for target in seeds:
        key = ident(target)
        seed_only = key[0] not in ownership[0]
        name = normalize_name(target['name'])
        manual_matches = {key} if key in manual_keys else set()
        if seed_only and not manual_matches:
            manual_matches = manual_names.get(name, set())
        if manual_matches:
            if len(manual_matches) == 1:
                _add_seed_urls(effective[next(iter(manual_matches))], [target], manual=True, testing=testing)
            continue
        if key in gap_keys:
            continue
        if key in suppressed or (seed_only and name in disabled_names):
            notes['derived_suppressed'] += 1
        elif not complete and len(effective) >= MAX_TARGETS:
            notes['derived_truncated'] += 1
        else:
            effective[key] = target
    for target in promoted:
        key = ident(target)
        name = normalize_name(target['name'])
        seed_only = key[0] not in ownership[0]
        if key in suppressed or (seed_only and name in disabled_names):
            notes['derived_suppressed'] += 1
            continue
        manual_matches = {key} if key in manual_keys else (manual_names.get(name, set()) if seed_only else set())
        if manual_matches:
            if len(manual_matches) == 1:
                base = effective[next(iter(manual_matches))]
                candidate = {**target, 'urls': [
                    u for u in target['urls'] if u not in target['official_urls']
                    or registrable_domain(u) in base['domains']]}
                _add_seed_urls(base, [candidate], testing=testing)
            continue
        if key in effective:
            base = effective[key]
            base['domains'].update(target['domains'])
            # Grant explicitly verified URLs even when the frozen/gap target
            # already supplied that URL as a third-party fetch target.
            _add_seed_urls(base, [target], testing=testing)
            base['official_urls'] = list(dict.fromkeys(base['official_urls'] + target['official_urls']))
        elif complete or len(effective) < MAX_TARGETS:
            effective[key] = target
        else:
            notes['derived_truncated'] += 1
    return list(effective.values())


def _branch_scope(url):
    """Path prefix identifying a branch, used to compare promoted evidence."""
    from ..util.source_policy import decoded_path
    return decoded_path(url).rstrip('/')


def _promoted_evidence_matches(row, url, evidence, fields):
    """A venue evidence row is misattributed only when a positive signal places it
    outside the registered branch: a different path on the same domain, a foreign
    location, or a conflicting Korean city. Missing location data is not a veto."""
    from ..util.source_policy import FOREIGN_CITY, FOREIGN_COUNTRY, city_tokens
    website = row.get('venue_website')
    if not website:
        return False
    venue_domain = registrable_domain(website)
    # Branch path comparison only makes sense within the registered domain; a
    # promoted page on another domain is not the same property path.
    scope = _branch_scope(website)
    if scope:
        if registrable_domain(url) == venue_domain:
            url_scope = _branch_scope(url)
            if url_scope != scope and not url_scope.startswith(scope + '/'):
                return False
        if registrable_domain(evidence) == venue_domain:
            ev_scope = _branch_scope(evidence)
            if ev_scope != scope and not ev_scope.startswith(scope + '/'):
                return False
    location = ' '.join(fields.get(k) or '' for k in ('address', 'sido', 'sigungu')).strip()
    if FOREIGN_COUNTRY.search(location) or FOREIGN_CITY.search(location):
        return False
    city = city_tokens(row.get('venue_city') or '')
    if not city:
        return True
    return not (city_tokens(location) - city)


def derive_promoted_targets(rows, *, recorded_official_urls, testing=False, directories=(), revoked=()):
    targets = {}
    profile = None  # loaded once: thousands of promoted rows re-read the profile otherwise
    for row in rows:
        kind = row['matched_kind']
        if kind == 'venue':
            if not row['venue_key']:
                continue
            vid, key = row['matched_id'], row['venue_key']
        elif kind == 'frozen':
            if not row['current_frozen_id']:
                continue
            domain = row['frozen_domain']
            vid = key = seed_target_identity(normalize_name(row['frozen_name']), domain)
        else:
            vid = key = 'seed:' + str(uuid5(NAMESPACE_URL, 'hanset-discovery:' + row['id']))
        url = row['fetch_url']
        from ..source_revocations import key as source_key
        from ..util.source_policy import FOREIGN_CITY
        row = dict(row)
        evidence = row.get('evidence_url')
        if (not evidence or is_collect_denied(evidence) or source_key(evidence) in revoked
                or source_key(url) in revoked or not row.get('record_key') or not row.get('revision')):
            continue
        try:
            fields = json.loads(row['fields_json'])
            location = ' '.join(fields.get(k) or '' for k in ('name','address','sido','sigungu'))
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        if (FOREIGN_CITY.search(location) or FOREIGN_CITY.search(row.get('venue_city') or '')
                or fields.get('name') and normalize_name(fields['name']) != normalize_name(row['name'])):
            continue
        if kind == 'venue' and row.get('venue_website') and not _promoted_evidence_matches(row, url, evidence, fields):
            continue
        try:
            canonical_requested_url(url, testing=testing)
        except ValueError:
            continue
        if is_article_title(row['name']):
            continue
        first_party = False
        if row['official'] and row.get('ownership_evidence') not in (None, '', 'matched_identity'):
            profile = load_profile() if profile is None else profile
            first_party = (official_site(url, profile=profile, directories=directories)
                           and official_site(evidence, profile=profile, directories=directories)
                           and registrable_domain(evidence) == registrable_domain(url))
        if kind == 'venue':
            if first_party:
                recorded_official_urls[vid, key].add(url)
            if row['venue_state'] == 'closed':
                continue
        domain = registrable_domain(url)
        target = targets.setdefault((vid, key), {
            'venue_id': vid, 'venue_key': key, 'name': row['name'], 'urls': [], 'official_urls': [],
            'domains': set(), 'scope_domains': set(), 'seed_urls': set(), 'discovery_urls': set(), 'tavily': None,
        })
        if url not in target['seed_urls']:
            target['urls'].append(url)
            target['scope_domains'].add(domain)
            target['seed_urls'].add(url)
            target['discovery_urls'].add(url)
        if first_party and url not in target['official_urls']:
            target['domains'].add(domain)
            target['official_urls'].append(url)
    return list(targets.values())


def lead_allowed(url, domains, *, testing):
    try:
        return isinstance(url, str) and _https_or_test(url, testing=testing) and domain_allowed(url, domains)
    except (ValueError, UnicodeError):
        return False


def search_specs(target):
    if target.get('official_urls', target['urls']):
        return ()
    return target.get('tavily_specs', [(target['tavily'], target['domains'])] if target['tavily'] else [])


def search_grant(target, spec):
    return deterministic_id('web-search', target['venue_id'], target['venue_key'], spec, sorted(target['domains']))


def _resolve_leads(target, spec, search, db, clock, *, testing):
    from ..util.source_policy import search_denied
    if (not target['domains'] or any(is_collect_denied(d) for d in target['domains'])
            or any(search_denied(spec[k]) for k in ('venue_id', 'field'))):
        return [], 'tavily_unbounded'
    if search is None or db is None:
        return None, 'tavily_skipped'
    try:
        outcome = search(db, spec['venue_id'], spec['field'], target='official_page', clock=clock)
    except Exception:
        return None, 'tavily_skipped'
    if getattr(outcome, 'status', '') != 'ok':
        reason = getattr(outcome, 'reason', '')
        revoked = reason in ('tavily_gap_missing', 'tavily_gap_resolved', 'tavily_unknown_venue',
                             'tavily_invalid_identity', 'tavily_venue_excluded')
        return ([] if revoked else None), reason if _TAVILY_REASON.fullmatch(reason or '') else 'tavily_skipped'
    accepted = {}
    unsafe = False
    for lead in getattr(outcome, 'leads', ()) or ():
        url = getattr(lead, 'url', '')
        if fetch_url_allowed(url, target['domains'], testing=testing):
            accepted.setdefault(canonical_requested_url(url, testing=testing), url)
        else:
            unsafe |= bool(url and lead_allowed(url, target['domains'], testing=testing))
    return list(accepted.values()), 'unsafe_url_skipped' if unsafe and not accepted else 'tavily_skipped'


def target_jobs(target, urls, *, testing, search_lead=False, dispatchable=True):
    official = target.get('official_urls', target['urls'])
    allowed = [u for u in official if not is_collect_denied(u) and official_site(
        u, directories=target.get('directory_domains', ()))]
    target = {**target, 'official_urls': allowed}
    authorized = {canonical_requested_url(u, testing=testing) for u in allowed
                  if domain_allowed(u, target['domains'])}
    grant = (authorized and not search_lead and not target.get('policy_incomplete')
             and not target.get('manual_identity_ambiguous'))
    fingerprint = target_fingerprint({**target, '_testing': testing}) if grant else None
    for url in urls:
        if is_collect_denied(url):
            continue
        auth = None
        if grant and (key := canonical_requested_url(url, testing=testing)) in authorized:
            auth = dict(requested_url=key, source_identity=key, final_url=key, target_fingerprint=fingerprint)
        yield {
            'venue_id': target['venue_id'], 'venue_key': target['venue_key'], 'name': target['name'],
            'url': url, 'domains': target['domains'],
            'scope_domains': target['domains'] if search_lead else target.get('scope_domains', target['domains']),
            'source_authorization': auth,
            'seed_url': url in target.get('seed_urls', ()),
            'discovery_url': search_lead or url in target.get('discovery_urls', ()),
            'dispatchable': dispatchable,
            'policy_incomplete': bool(target.get('policy_incomplete')),
            'shared_domains': target.get('shared_domains', ()),
            'branch_urls': target.get('branch_urls', ()),
            'manual_followup': bool(target.get('policy_incomplete') and not search_lead
                                    and domain_allowed(url, target['domains'])),
        }


def resolve_jobs(targets, *, search, db, clock, testing, lead_cache=None, no_search=()):
    """Emit each current grant before the fetch queue deduplicates by URL."""
    jobs, notes = [], []
    for target in targets:
        jobs.extend(target_jobs(target, target['urls'], testing=testing))
        # Retain cached grants for reconciliation without dispatching a search.
        restricted = ((target['venue_id'], target['venue_key']) in no_search
                      or bool(target['urls']) and all(is_collect_denied(url) for url in target['urls']))
        for spec, domains in search_specs(target):
            grant_target = {**target, 'domains': domains}
            key = search_grant(grant_target, spec)
            if restricted:
                urls, reason = None, 'published_search_held'
            else:
                urls, reason = _resolve_leads(grant_target, spec, search, db, clock, testing=testing)
            if lead_cache is not None:
                urls = lead_cache(key, urls)
            accepted = [url for url in (urls or ()) if fetch_url_allowed(url, domains, testing=testing)]
            dispatchable = not restricted and db is not None and search is not None
            jobs.extend(target_jobs(grant_target, accepted, testing=testing, search_lead=True,
                                    dispatchable=dispatchable))
            if not accepted or not dispatchable or reason == 'unsafe_url_skipped':
                notes.append({'url': '', 'disposition': reason})
    return jobs, notes


def eligible_jobs(jobs, *, grant_scope, testing):
    """Apply the same URL and identity guards before reconciling web grants."""
    from .ground import secrets

    credentials = secrets()
    eligible, notes, unsafe = [], [], 0
    for job in jobs:
        try:
            url = canonical_requested_url(job['url'], testing=testing)
        except (ValueError, TypeError):
            unsafe += 1
            notes.append({'url': '', 'disposition': 'unsafe_url_skipped'})
            continue
        if (any(job.get(k) and is_collect_denied(job[k]) for k in ('parent_url','fetch_url','final_url'))
                or not venue_identity_safe(job['venue_id'], job['venue_key'], credentials)
                or not fetch_url_allowed(job['url'], job['scope_domains'], testing=testing)):
            unsafe += 1
            continue
        eligible.append({**job, 'requested_url': url, 'grant_scope': grant_scope})
    return eligible, notes, unsafe


def restrict_targets(targets, directories=frozenset(), *, complete=True, recorded=(), revoked=()):
    """Apply policy after unions, including frozen and promoted URLs."""
    result = []
    from collections import defaultdict
    from ..util.urls import canonicalize
    owners, domain_owners = defaultdict(set), defaultdict(set)
    profile = load_profile()
    def owner(key, url):
        owners[canonicalize(url)].add(key)
        domain_owners[registrable_domain(url)].add(key)

    # Include registered properties even when they currently have no open gaps.
    for venue in recorded:
        site = venue.get('website')
        if site and official_site(site, profile=profile, directories=directories):
            owner((venue['venue_id'], venue['venue_key']), site)
    for row in targets:
        from ..source_revocations import key as source_key
        from ..util.source_policy import FOREIGN_CITY
        if FOREIGN_CITY.search(row.get('name', '')):
            continue
        urls = [u for u in row['urls'] if not is_collect_denied(u) and source_key(u) not in revoked]
        if row['urls'] and not urls:
            continue
        if not urls and not row.get('tavily') and not row.get('tavily_specs'):
            continue
        domains = {d for d in row['domains'] if official_site('https://' + d, profile=profile,
                                                              directories=directories)}
        allowed = [u for u in row.get('official_urls', urls) if u in urls
                   and registrable_domain(u) in domains and official_site(u, profile=profile, directories=directories)]
        clean = {**row, 'urls': urls, 'official_urls': allowed, 'domains': domains}
        if not domains or len(urls) != len(row['urls']):
            clean.update(tavily=None, tavily_specs=[])
        if directories:
            clean['directory_domains'] = frozenset(directories)
        if not complete:
            clean['policy_incomplete'] = True
            clean['official_urls'] = []
        for u in allowed:
            owner((row['venue_id'], row['venue_key']), u)
        result.append(clean)
    for row in result:
        def unique(url):
            keys = owners[canonicalize(url)]
            # Frozen discovery leads cannot displace a unique registered owner.
            registered = {k for k in keys if not k[0].startswith('seed:')}
            return (registered or keys) == {(row['venue_id'], row['venue_key'])}
        row['official_urls'] = [u for u in row['official_urls'] if unique(u)]
        shared = frozenset(domain for domain in row['domains'] if len(domain_owners[domain]) > 1)
        if shared:
            row['shared_domains'] = shared
            row['branch_urls'] = frozenset(map(canonicalize, row['official_urls']))
    return result
