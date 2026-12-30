"""De-identified public, target and collector fixtures. No network, model or deployment."""
from contextlib import closing
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import os
import sqlite3

import pytest

from hanset_active.collect import changes, ground, policy_audit, runtime, store
from hanset_active.collect import published_gaps as gaps, target_inventory
from hanset_active.collect.plan import digest, identity
from hanset_active.collect.targets import source_authorization
from hanset_active.util.timeutil import FakeClock, KST
from tests.active_bot.test_collect_plan import save_targets
from tests.active_bot.test_collect_promotion import approval
from hanset_active.collect.config import CollectSettings
from hanset_active.collect.diagnostic_db import ledger
from hanset_active.collect.ground import offline_diagnostics
from hanset_active.collect.store import connect as collector
from hanset_active.db import connect
from tests.active_bot.test_collect_changes import TARGET, URL, observe

TODAY = date(2026, 12, 20)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.delenv('HANSET_COLLECT_PROMOTION_POLICY', raising=False)
    monkeypatch.setenv('HANSET_DATA_DIR', str(tmp_path))
    settings = CollectSettings(data_dir=tmp_path/'ig', active_dir=tmp_path/'active', twin_dir=tmp_path/'twin')
    settings.data_dir.mkdir()
    with offline_diagnostics():
        yield settings


@pytest.fixture
def public(workspace, tmp_path, monkeypatch):
    site = gaps._builder()
    monkeypatch.setattr(site, 'ROOT', tmp_path / 'site')
    monkeypatch.setattr(site, 'DATA', tmp_path)
    monkeypatch.setattr(site, 'CLOSED_ALL', {})
    content = site.ROOT / 'content'
    content.mkdir(parents=True)
    for name in ('ads', 'events', 'events_en'):
        (content / (name + '.json')).write_text('{}')
    for name in ('events', 'boxes'):
        (tmp_path / (name + '.csv')).write_text('name\n')
    (tmp_path / 'saunas.csv').write_text(
        'name,confidence,price_krw,source_url,website,city,last_verified\n'
        f'Example Sauna,high official,24000,{URL},{URL},Seoul,2026-09-20\n'
        f'Fixture,high official,18000,{URL},{URL},Seoul,2026-09-21\n')
    facts = [['Price', '{price}'], ['Hours', '07:00-12:00'], ['Entry', 'Visitors welcome']]
    base = {'title': 'Fixture', 'csv': 'saunas', 'kind': '호텔 사우나', 'location': 'Seoul',
            'summary': 'Example', 'status': 'verified'}
    venues = {
        'Example Sauna': {**base, 'slug': 'sample', 'facts': []},
        'Fixture': {**base, 'slug': 'fixture', 'facts': facts, 'sunday_evidence': {
            'status': 'no', 'source_kind': 'official_page', 'source_url': URL, 'checked_on': '2026-12-18'}},
    }
    (content / 'venues.json').write_text(json.dumps(venues))
    (content / 'venues_en.json').write_text(json.dumps({v['slug']: v for v in venues.values()}))
    (workspace.data_dir/'site_slug_map.json').write_text(json.dumps({
        TARGET['venue_id']: {'venue_key': TARGET['venue_key'], 'site_slug': 'sample'}}))
    return workspace


def inventory():
    return {'authorization': [{**TARGET, 'official_urls': [URL]}], 'disabled': [],
            'recorded_venues': [{**TARGET, 'state': 'active', 'website': URL}]}


def test_public_metrics_match_builder_and_release(public, tmp_path):
    dist = tmp_path / 'dist'
    (dist / 'finder').mkdir(parents=True)
    site = gaps._builder()
    cards = ''.join(site.venue_card(v, TODAY) for v in site.load(TODAY)[0])
    (dist / 'finder/index.html').write_text(cards)
    result = gaps.report(public, inventory(), TODAY, dist=dist)
    counts = result['summary']
    assert (counts['published'], counts['price_gap'], counts['sunday_unknown'],
            counts['double_gap'], counts['unmapped']) == (2, 1, 1, 1, 1)
    assert counts['csv_price_present'] == 2 and counts['headline_bound'] == 1
    assert counts['current_target'] == counts['collector_official_urls'] == 1
    assert counts['official_source_available'] == 0 and not result['official_priority']
    assert counts['stale_fields'] == {'venue': 1}
    assert counts['due_soon_fields'] == {'venue': 1, 'hours': 1, 'price': 1, 'access': 1}
    assert counts['finder_html'] == {'cards': 2, 'extra_cards': 0, 'missing_or_changed': 0}
    first, second = result['venues']
    assert first['site_slug'] == 'sample' and first['priority'] == 1
    assert first['collection_priority'] is None
    assert gaps._published(TODAY, core_only=True) == {
        'sample': {'price_verified': False, 'sunday_verified': False},
        'fixture': {'price_verified': True, 'sunday_verified': True}}
    assert second['sunday'] == 'no' and second['checks']['sunday']['days'] == 2
    assert second['blocking_reason'] == 'unmapped'
    assert 'Example Sauna' not in json.dumps(result) and URL not in json.dumps(result)
    assert TARGET['venue_key'] not in json.dumps(result)
    (dist / 'finder/index.html').write_text(cards.replace('data-price="1"', 'data-price="0"'))
    assert gaps.report(public, None, TODAY, dist=dist)['summary']['finder_html']['missing_or_changed'] == 1


def test_sunday_requires_regular_specific_evidence_and_conflicts_are_held(public, monkeypatch):
    site = gaps._builder()
    venue = site.load(TODAY)[0][0]
    venue['facts'] = [['Hours', 'Open daily 07:00-18:00']]
    venue['facts_ko'] = venue['facts']
    assert gaps._public_fields(site, venue, TODAY, True)['sunday'] == 'unk'
    monkeypatch.setattr(site, 'CLOSED_ALL', {'sample': {'closed': site.SUNDAY_CLOSURE,
                        'source': 'Official page', 'url': URL, 'checked': '2026-12-19', 'until': '2026-12-31'}})
    assert gaps._public_fields(site, venue, TODAY, True)['sunday'] == 'unk'
    venue['c']['sunday_evidence'] = {'status': 'yes', 'source_kind': 'official_page',
                                      'source_url': URL, 'checked_on': '2026-12-21'}
    assert gaps._public_fields(site, venue, TODAY, True)['sunday'] == 'unk'
    venue['c']['sunday_evidence']['checked_on'] = '2026-12-19'
    assert gaps._public_fields(site, venue, TODAY, True)['sunday'] == 'yes'
    venue['facts'] = [['Sunday', 'Closed']]
    assert gaps._public_fields(site, venue, TODAY, True)['sunday_conflict']


def test_identity_missing_and_ambiguous_are_distinct(public):
    path = public.data_dir/'site_slug_map.json'
    path.write_text('{"v":{},"v":{"venue_key":"second","site_slug":"sample"}}')
    with pytest.raises(ValueError, match='mapping_invalid'):
        gaps.report(public, inventory(), TODAY)
    path.write_text(json.dumps({v: {'venue_key': v, 'site_slug': 'sample'} for v in ('a', 'b')}))
    result = gaps.report(public, inventory(), TODAY)
    assert result['summary']['duplicate_mappings'] == 1
    assert result['venues'][0]['blocking_reason'] == 'duplicate_mapping'
    assert result['venues'][0]['current_target'] is None
    path.unlink()
    result = gaps.report(public, None, TODAY)
    assert result['summary']['unmapped'] is None
    assert result['summary']['current_target'] is None
    assert result['venues'][0]['blocking_reason'] == 'mapping_unavailable'


def test_duplicate_twin_binding(public):
    public.twin_dir.mkdir()
    (public.data_dir/'site_slug_map.json').write_text(json.dumps({
        TARGET['venue_id']: {'venue_key': TARGET['venue_key'], 'site_slug': 'sample'},
        'other': {'venue_key': 'second', 'site_slug': 'fixture'}}))
    with closing(sqlite3.connect(public.twin_dir / 'twin.sqlite3')) as db:
        db.executescript("""CREATE TABLE candidate_branches(subject_ref,branch_id);
            CREATE TABLE entities(entity_id,entity_type);
            INSERT INTO entities VALUES ('shared','branch');
            INSERT INTO candidate_branches VALUES ('active:example-sauna','shared'),('active:second','shared');""")
    report = gaps.report(public, inventory(), TODAY)
    assert report['summary']['twin_mapped'] == 2
    assert {row['blocking_reason'] for row in report['venues']} == {'duplicate_twin_branch'}


def test_authorized_first_observation_can_only_prompt_review(public):
    approval = {'venue_id': TARGET['venue_id'], 'venue_key': TARGET['venue_key'], 'source_url': URL,
                'source_kind': 'web', 'domain_boundary_reviewed': True, 'registrable_domain': 'venue.example',
                'document_origin_group': 'fixture', 'approved_at': '2026-10-01'}
    (public.data_dir/'promotion_policy.json').write_text(json.dumps({'schema_version': 1, 'approvals': [approval]}))
    before = gaps.report(public, inventory(), TODAY)
    assert before['official_priority'] == ['sample']
    assert before['venues'][0]['collection_priority'] == 0
    with closing(collector(public.data_dir)) as db:
        observe(db)
    report = gaps.report(public, inventory(), TODAY)
    sample = report['venues'][0]
    assert report['summary']['active_baselines'] == report['summary']['venues_with_baselines'] == 1
    assert sample['first_evidence_review'] == ['hours'] and not sample['hours_verified']
    assert sample['unwatched_fields'] == ['closures', 'price_day_pass']
    assert sample['recommended_action'] == 'review_first_evidence'
    assert report['auto_publish_to_site'] is False and '07:00' not in json.dumps(report)
    aged = gaps.report(public, inventory(), TODAY + timedelta(days=91))['venues'][0]
    assert not aged['first_evidence_review']
    revoked = inventory()
    revoked['authorization'].clear()
    row = gaps.report(public, revoked, TODAY)['venues'][0]
    assert not row['first_evidence_review'] and 'hours' in row['unwatched_fields']


def test_inventory_explains_full_target_diff_without_private_identity(workspace):
    previous = inventory()
    prior = target_inventory.report(workspace, previous, TODAY)
    path = workspace.data_dir/'prior.json'
    path.write_text(json.dumps(prior))
    assert TARGET['venue_key'] not in path.read_text() and URL not in path.read_text()
    with closing(connect(workspace.active_dir/'active.sqlite3')) as db:
        with db:
            db.execute("INSERT INTO review_queue(review_id,kind,venue_id) VALUES ('q','article_title',?)",
                       (TARGET['venue_id'],))
    current = inventory()
    current['authorization'] = [{**current['authorization'][0], 'venue_id': 'other', 'venue_key': 'other',
                                  'tavily_specs': []}]
    result = target_inventory.report(workspace, current, TODAY, previous=path)
    assert result['diff']['net'] == 0
    assert result['diff']['removed_by_reason'] == {'article_title': 1}
    assert result['diff']['added_by_origin'] == {'manual': 1}
    current = inventory()
    current['authorization'][0]['official_urls'] = []
    result = target_inventory.report(workspace, current, TODAY, previous=path)
    assert result['diff']['lost_official_urls'] == 1 and len(result['diff']['changed_targets']) == 1
    path.write_text('{"targets": 3}')
    with pytest.raises((KeyError, ValueError)):
        target_inventory.report(workspace, current, TODAY, previous=path)


def test_ledger_never_creates_state_reads_wal_and_rejects_changes(tmp_path):
    path = tmp_path / 'db.sqlite3'
    with ledger(path) as db:
        assert db is None
    assert not path.exists()
    with closing(sqlite3.connect(path)) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('CREATE TABLE audit(count INTEGER)')
        with writer:
            writer.execute('INSERT INTO audit VALUES (1)')
        with ledger(path) as db:
            assert db.execute('SELECT count FROM audit').fetchone()['count'] == 1
            with pytest.raises(sqlite3.OperationalError):
                db.execute('DELETE FROM audit')
    assert list(tmp_path.iterdir()) == [path]
    with ledger(path) as db:
        assert db.execute('SELECT count FROM audit').fetchone()[0] == 1
    assert list(tmp_path.iterdir()) == [path]
    with pytest.raises(sqlite3.OperationalError, match='database_changed'):
        with ledger(path):
            os.utime(path, ns=(1, 1))
    (tmp_path / 'db.sqlite3-wal').touch()
    with pytest.raises(sqlite3.OperationalError, match='database_transition'):
        with ledger(path):
            pytest.fail('partial WAL state should be unavailable')


def test_collect_cli_uses_fixture_stores_and_never_initializes_missing_inputs(public, monkeypatch, capsys):
    from hanset_active.cli import main
    from hanset_active.collect import ground

    monkeypatch.setenv('HANSET_IG_DIR', str(public.data_dir))
    monkeypatch.setenv('HANSET_TWIN_DIR', str(public.twin_dir))
    monkeypatch.setattr(ground, 'qwen_key', lambda: pytest.fail('credential read'))
    command = ['--data-dir', str(public.active_dir), 'collect']
    assert main([*command, 'gaps', '--published', '--json']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['summary']['published'] == 2 and result['sources']['inventory'] is False
    assert not public.active_dir.exists() and not public.twin_dir.exists()
    assert not (public.data_dir / 'collector.sqlite3').exists()
    assert main([*command, 'inventory']) == 2
    assert json.loads(capsys.readouterr().out)['state'] == 'error'

    with closing(connect(public.active_dir/'active.sqlite3')):
        pass
    (public.data_dir/'web_targets.json').write_text(json.dumps({'schema_version': 1, 'targets': [{
        'venue_id': TARGET['venue_id'], 'venue_key': TARGET['venue_key'],
        'name': TARGET['name'], 'official_urls': [URL],
    }]}))
    before = set(public.active_dir.iterdir())
    assert main([*command, 'inventory', '--json']) == 0
    saved = capsys.readouterr().out
    assert URL not in saved and TARGET['venue_key'] not in saved
    path = public.data_dir/'yesterday.json'
    path.write_text(saved)
    assert main([*command, 'inventory', '--previous', str(path)]) == 0
    assert json.loads(capsys.readouterr().out)['diff']['net'] == 0
    assert set(public.active_dir.iterdir()) == before


def test_saved_children_never_inherit_parent_approval_or_publish_claims(public, monkeypatch):
    from datetime import datetime
    from hanset_active.collect import store
    from hanset_active.collect.ground import ground
    from hanset_active.collect.targets import source_authorization
    from hanset_active.util.timeutil import FakeClock, KST

    at = datetime(2026, 12, 18, 12, tzinfo=KST)
    monkeypatch.setattr(gaps, 'kst_now', lambda: at + timedelta(days=2))
    text = '1일권 20,000원'
    kept, _ = ground(text, [{'field': 'price_day_pass', 'quote': text,
                             'value': {'amount': 20000, 'ticket': 'day_pass'}}], web=True)
    assert kept

    def save(db, url, *, final=None, parent=None, empty=False):
        store.record(db, kind='web', url=url, text_hash=store.digest('blank' if empty else text),
                     disposition='applied', claims=[] if empty else kept, seen_at=at.isoformat(),
                     venue_id=TARGET['venue_id'], venue_key=TARGET['venue_key'], grant_scope='default',
                     parent_url=parent, requested_url=url, final_url=final or url, clock=FakeClock(at),
                     hash_version=store.FULL_HASH_VERSION, domains=TARGET['domains'],
                     authorization=source_authorization(TARGET, url))

    with closing(collector(public.data_dir)) as db:
        save(db, URL)
        save(db, URL + '/fees', parent=URL)
        save(db, URL + '/booking', parent=URL)
        save(db, URL + '/price', parent=URL, final=URL)
        save(db, 'https://venue.example/other/fees', parent=URL)
        save(db, 'https://blog.venue.example/hours/fees', parent=URL)
    assert gaps.report(public, inventory(), TODAY)['summary']['stored_coverage']['state'] == 'held'
    approval = {'venue_id': TARGET['venue_id'], 'venue_key': TARGET['venue_key'], 'source_url': URL,
                'source_kind': 'web', 'domain_boundary_reviewed': True, 'registrable_domain': 'venue.example',
                'document_origin_group': 'fixture', 'approved_at': '2026-10-01'}
    (public.data_dir/'promotion_policy.json').write_text(json.dumps({'schema_version': 1, 'approvals': [approval]}))
    result = gaps.report(public, inventory(), TODAY)
    sample = result['venues'][0]
    assert sample['stored_coverage'] == {'subpages_for_review': 1, 'direct_claims': {'price_day_pass': 1}}
    assert result['summary']['stored_coverage']['venues_with_direct_claims'] == {'price_day_pass': 1}
    assert not sample['price_verified'] and not sample['sunday_verified']
    assert URL not in json.dumps(result) and '20000' not in json.dumps(result)
    changed = inventory()
    changed['authorization'][0]['official_urls'].append(URL + '/guide')
    held = {'subpages_for_review': 0, 'direct_claims': {}}
    assert gaps.report(public, changed, TODAY)['venues'][0]['stored_coverage'] == held
    future = TODAY + timedelta(days=91)
    with monkeypatch.context() as clock:
        clock.setattr(gaps, 'kst_now', lambda: at + timedelta(days=93))
        assert gaps.report(public, inventory(), future)['venues'][0]['stored_coverage'] == held
    with closing(collector(public.data_dir)) as db:
        save(db, URL, empty=True)
        db.execute("UPDATE web_receipt_scopes SET binding_current=0 WHERE parent_url IS NOT NULL")
        db.commit()
    result = gaps.report(public, inventory(), TODAY)
    assert result['venues'][0]['stored_coverage'] == held
    (public.data_dir/'site_slug_map.json').unlink()
    assert gaps.report(public, inventory(), TODAY)['summary']['stored_coverage']['state'] == 'held'


NOW = datetime(2026, 12, 20, 12, tzinfo=KST)
SEEN = NOW - timedelta(days=1)
OTHER = URL + '/fees'
PAIR = {**TARGET, 'urls': [URL, OTHER]}


def _approve(target, url):
    return approval(url, venue_id=target['venue_id'], venue_key=target['venue_key'])


def _json(path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(data))


def _policy(settings, approvals):
    path = settings.data_dir / 'promotion_policy.json'
    _json(path, {'schema_version': 1, 'approvals': approvals})
    return path


def _map(settings, *pairs):
    _json(settings.data_dir / 'site_slug_map.json', {
        t['venue_id']: {'venue_key': t['venue_key'], 'site_slug': slug} for t, slug in pairs})


def _stores(settings, *targets):
    save_targets(settings.data_dir / 'web_targets.json', targets)
    with closing(connect(settings.active_dir / 'active.sqlite3')) as db, db:
        for t in targets:
            db.execute("""INSERT INTO venues(venue_id,venue_key,name,type,state,website)
                          VALUES (?,?,?,'sauna','active',?)""", (*identity(t), t['name'], t['urls'][0]))
    with closing(runtime.connect(settings.active_dir)), closing(collector(settings.data_dir)):
        pass
    settings.twin_dir.mkdir()
    with closing(sqlite3.connect(settings.twin_dir / 'twin.sqlite3')) as db:
        db.executescript("""CREATE TABLE candidate_branches(subject_ref,branch_id);
                            CREATE TABLE entities(entity_id,entity_type);""")
    return _policy(settings, [_approve(t, url) for t in targets for url in t['urls']])


def _record(db, target=TARGET, url=URL, *, at=SEEN, amount=20000, empty=False, rules=False,
            facts_only=False, parent=None, final=None, tag='', qualifiers=None, detected=False, extra=(),
            refresh=False):
    value = {'ticket': 'day_pass', 'amount': amount, **(qualifiers or {})}
    prefix = '평일 ' if value.get('scope') == 'weekday' else ''
    label = '1일권' if value['ticket'] == 'day_pass' else '드롭인'
    quote = f'{prefix}{label} {amount:,}원'
    text = '\n'.join([quote, *(item['quote'] for item in extra)])
    kept, _ = ground.ground(text, [{'field': 'price_day_pass', 'quote': quote, 'value': value}, *extra], web=True)
    assert len(kept) == len(extra) + 1
    if rules:
        for c in kept:
            c['rules_version'] = '1.0.0'
    auth = source_authorization(target, url, final)
    content = store.digest('blank' if empty else text + tag)
    _, ids = store.record(db, kind='web', url=url, text_hash=content, claims=[] if empty else kept,
                          disposition='rules_only' if rules else 'applied', seen_at=at.isoformat(),
                          venue_id=target['venue_id'], venue_key=target['venue_key'], grant_scope='default',
                          requested_url=url, final_url=final or url, parent_url=parent, clock=FakeClock(at),
                          hash_version=store.FULL_HASH_VERSION, domains=target['domains'], authorization=auth,
                          facts_only=facts_only, refresh=refresh)
    if detected:
        claims = [c for c in store.read_claims(db) if c['claim_id'] in ids]
        observation = {**target, 'url': url, 'final_url': url, 'seen_at': at.isoformat(),
                       'content_hash': content, 'source_authorization': auth}
        assert changes.insert_observation(db, observation, claims)
        assert changes.process_pending(db, [target])['processed'] == 1
    return ids


def _files(root):
    return {p.relative_to(root): (sha256(p.read_bytes()).digest(), p.stat().st_mtime_ns)
            if p.is_file() else None for p in root.rglob('*')}


def _explain(settings, now=NOW):
    root = settings.data_dir.parent
    before = _files(root)
    report = gaps.explain_report(settings, now)
    assert _files(root) == before
    detail = report['explain']
    public = json.dumps(report)
    assert not any(term in public for term in (URL, TARGET['venue_key'], 'https://', str(root), 'HANSET_',
                                               'Example Sauna', '20,000', 'venue.example'))
    assert not report['auto_publish_to_site'] and report['rights'] == 'internal_review_only'
    assert detail['snapshot_consistency'] == 'unknown'
    assert detail['counts']['published_slugs'] == len(detail['by_slug']) == report['summary']['published']
    for side in ('by_slug', 'by_approval'):
        assert sum(detail['primary_counts'][side].values()) == len(detail[side])
        for r in detail[side]:
            assert r['primary_result'] in r['reasons']
            assert r['first_failure'] is None or r['first_failure'] == r['primary_result']
            assert len(set(r['reasons'])) == len(r['reasons'])
    return detail


def _row(detail, url=URL):
    return next(r for r in detail['by_approval'] if r['url_ref'] == digest(['url', url]))


def _slug(detail, slug='sample'):
    return next(r for r in detail['by_slug'] if r['site_slug'] == slug)


def _branch(n):
    return {**TARGET, 'venue_id': f'branch-{n}', 'venue_key': f'same-name-{n}',
            'urls': [f'https://branch{n}.example/fees'], 'domains': {f'branch{n}.example'}}


def test_bidirectional_counts_and_latest_paths(public, monkeypatch):
    # Extend only the isolated builder inputs. No real branch identity is required.
    site = gaps._builder()
    for name, key in (('venues', 'Example Sauna'), ('venues_en', 'sample')):
        path = site.ROOT / 'content' / (name + '.json')
        data = json.loads(path.read_bytes())
        for n in range(47):
            data[f'Other {n}' if name == 'venues' else f'other-{n}'] = {**data[key], 'slug': f'other-{n}'}
        _json(path, data)
    with (site.DATA / 'saunas.csv').open('a') as csv:
        for n in range(47):
            csv.write(f'Other {n},high official,,{URL},{URL},Seoul,2026-12-01\n')
    first, second = _branch(2), _branch(3)
    _stores(public, PAIR, first, second)
    _map(public, (PAIR, 'unlisted'), (first, 'nonpublic'))
    with closing(collector(public.data_dir)) as db:
        for url in PAIR['urls']:
            _record(db, PAIR, url, facts_only=True)
    detail = _explain(public)
    counts = detail['counts']
    assert detail['state'] == 'ok', detail['inputs']
    assert (counts['approval_rows'], counts['distinct_urls'], counts['distinct_venues'],
            counts['published_slugs'], counts['linked_venues']) == (4, 4, 3, 49, 0)
    assert _row(detail)['primary_result'] == 'not_published'
    assert all(r['site_slug'] is None for r in detail['by_approval'])
    assert 'nonpublic' not in json.dumps(detail)
    _map(public, (PAIR, 'sample'))
    detail = _explain(public)
    counts = detail['counts']
    assert counts['approved_published_venues'] == counts['mapped_published_venues'] == 1
    assert counts['linked_venues'] == counts['linked_fields'] == counts['linked_field_scopes'] == 1
    assert counts['approval_sql_rows'] == counts['matched_receipt_rows'] == counts['matched_claim_rows'] == 2
    assert detail['totals']['independent_pairs'] == 0 and counts['current_official_candidates'] == 1
    assert _slug(detail)['stored_coverage']['direct_claims'] == {'price_day_pass': 2}
    assert len(_slug(detail)['approval_indices']) == 2
    assert _row(detail)['venue_ref'] == digest(identity(PAIR))
    assert _row(detail)['claims'][0]['candidate_ref'] == _row(detail, OTHER)['claims'][0]['candidate_ref']
    _map(public, (PAIR, 'sample'), (first, 'sample'))
    detail = _explain(public)
    assert detail['counts']['linked_venues'] == 0
    assert _row(detail)['primary_result'] == _slug(detail)['primary_result'] == 'duplicate_mapping'


@pytest.mark.parametrize('blank', [URL, OTHER])
def test_latest_empty_receipt_belongs_to_one_approval(public, blank):
    _stores(public, PAIR)
    with closing(collector(public.data_dir)) as db:
        for url in PAIR['urls']:
            _record(db, PAIR, url)
        _record(db, PAIR, blank, at=NOW, empty=True)
    result = _explain(public)
    assert result['approved_evidence']['current'] == 2
    assert result['totals']['current_official'] == 1
    assert result['counts']['linked_fields'] == 1
    assert _slug(result)['stored_coverage']['direct_claims'] == {'price_day_pass': 1}
    for url in PAIR['urls']:
        row = _row(result, url)
        assert row['direct_claims'] == int(url != blank)
        assert row['approved_evidence_state'] == 'current'
        assert (row['primary_result'] == 'empty_extraction') == (url == blank)
        assert row['claims'][0]['latest'] == (url != blank)
    assert 'empty_extraction' in _slug(result)['reasons']
    assert not _slug(result)['first_failure']


@pytest.mark.parametrize('agency', [False, True])
def test_one_saved_collector_snapshot_for_inventory_and_both_tables(public, monkeypatch, agency):
    url = 'https://agency.go.kr/pools/north/hours' if agency else URL
    domain = 'agency.go.kr' if agency else 'venue.example'
    target = {**TARGET, 'urls': [url], 'domains': {domain}}
    _stores(public, target)
    _policy(public, [{**_approve(target, url), 'registrable_domain': domain}])
    with closing(collector(public.data_dir)) as db:
        _record(db, target, url)
    # A later snapshot would hide the claim behind an empty receipt.
    later = public.data_dir.parent / 'later'
    with closing(collector(later)) as db:
        _record(db, target, url)
        _record(db, target, url, at=NOW, empty=True)
    original = sqlite3.connect
    opened = []
    path = public.data_dir / 'collector.sqlite3'

    def changing_snapshot(database, *args, **kwargs):
        if str(database).startswith(path.as_uri() + '?'):
            opened.append(True)
            if len(opened) > 1:
                database = database.replace(path.as_uri(), (later / path.name).as_uri())
        return original(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', changing_snapshot)
    result = _explain(public)
    assert _row(result, url)['direct_claims'] == 1
    assert _slug(result)['stored_coverage']['direct_claims'] == {'price_day_pass': 1}
    assert len(opened) == 1


@pytest.mark.parametrize('duplicate', [False, True])
def test_inventory_and_intersection_use_one_finder_snapshot(public, monkeypatch, duplicate):
    from hanset_active.collect import published_priority

    outbox, request, ids = _mixed_request(public)
    _deployed_batch(public, outbox, request, ids)
    other = _branch(2)
    _map(public, (TARGET, 'sample'), (other, 'fixture'))
    shared = {v['venue_key']: 'shared' for v in (TARGET, other)}
    reads, holds = [], []
    original = gaps.current_inventory

    def changing_twin(settings, **kwargs):
        reads.append(True)
        return shared if (len(reads) == 1) == duplicate else {}

    def inventory_with_hold(*args, **kwargs):
        current = original(*args, **kwargs)
        holds.append(current['published_gaps'][identity(TARGET)].hold)
        return current

    monkeypatch.setattr(gaps, 'current_inventory', inventory_with_hold)
    for module in (gaps, published_priority):
        monkeypatch.setattr(module, '_twin', changing_twin)
    detail = _explain(public)
    assert len(reads) == 1
    assert holds == ['published_ambiguous' if duplicate else None]
    assert detail['counts']['linked_fields'] == (0 if duplicate else 3)
    assert detail['counts']['reflected_fields'] == int(not duplicate)
    assert _slug(detail)['primary_result'] == ('duplicate_twin_branch' if duplicate else 'reflected')


def test_policy_resolution_one_read_and_deny_invalid_override(public, monkeypatch):
    from hanset_active.collect import promotion_policy
    path = _stores(public, PAIR)
    calls = []
    original = promotion_policy.load_policy

    def tracked(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(promotion_policy, 'load_policy', tracked)
    default = _explain(public)['policy']
    assert len(calls) == 1 and default['resolution'] == 'default' and default['approval_rows'] == 2
    override = public.active_dir / path.name
    data = json.loads(path.read_bytes())
    data['approvals'].reverse()
    _json(override, data)
    path.unlink()
    assert _explain(public)['policy'] == {'resolution': 'absent', 'approval_rows': 0, 'fingerprint': None}
    monkeypatch.setenv('HANSET_COLLECT_PROMOTION_POLICY', str(override))
    assert _explain(public)['policy'] == {**default, 'resolution': 'override'}
    _json(path, data)
    _json(override, {'schema_version': 1, 'approvals': []})
    assert _explain(public)['policy'] == {'resolution': 'override', 'approval_rows': 0,
                                          'fingerprint': digest([])}
    for bad in ('{', '{"schema_version":1,"approvals":[],"approvals":[]}',
                json.dumps({'schema_version': 1, 'approvals': [approval(URL, approved_at='2030-01-01')]}), None):
        if bad:
            override.write_text(bad)
        else:
            override.unlink()
        result = _explain(public)
        assert result['policy'] == {'resolution': 'invalid', 'approval_rows': None, 'fingerprint': None}
        assert result['state'] == 'partial' and result['counts']['linked_fields'] is None
        assert result['counts']['distinct_urls'] is None and len(result['by_slug']) == 2
        assert _slug(result)['blocking_reason'] == 'unknown'
        assert _slug(result)['official_source_available'] is None


@pytest.mark.parametrize('state', ['empty_body', 'pending_extraction', 'empty_extraction', 'missing_receipt'])
def test_fetch_without_receipt_and_newer_empty_body(public, state):
    _stores(public, TARGET)
    result = _explain(public)
    assert result['inputs']['collector'] == 'ok'
    assert result['counts']['matched_receipt_rows'] == 0
    assert _row(result)['primary_result'] == 'not_collected'
    with closing(collector(public.data_dir)) as db:
        if state == 'empty_body':
            _record(db)
        store.remember_web_target_observation(db, URL, 'applied' if state == 'missing_receipt' else state,
                                              observed_at=NOW.isoformat(), identity_mode='escaped_path')
    result = _explain(public)
    assert _row(result)['primary_result'] == state
    assert result['counts']['linked_fields'] == 0
    if state == 'empty_body':
        assert _row(result)['latest_receipt'] == 'applied'
        assert _row(result)['direct_claims'] == result['totals']['current_official'] == 1


def test_shared_or_reassigned_fetch_is_never_attributed(public):
    other = {**_branch(2), 'urls': [URL], 'domains': TARGET['domains']}
    _stores(public, TARGET, other)
    _policy(public, [_approve(TARGET, URL)])
    with closing(collector(public.data_dir)) as db:
        store.remember_web_target_observation(db, URL, 'empty_body', observed_at=NOW.isoformat())
    result = _explain(public)
    assert _row(result)['latest_fetch'] == 'unknown'
    assert 'empty_body' not in _row(result)['reasons']
    save_targets(public.data_dir / 'web_targets.json', [TARGET])
    with closing(collector(public.data_dir)) as db:
        _record(db, other)
    assert _row(_explain(public))['latest_fetch'] == 'unknown'


@pytest.mark.parametrize('flip', [False, True])
def test_rules_classification_follows_claim_not_backlog(public, flip, monkeypatch):
    monkeypatch.setenv("HANSET_COLLECT_MODEL_ONLY", "deepseek")
    _stores(public, PAIR)
    reserved, waiting = PAIR['urls'][::(-1 if flip else 1)]
    with closing(collector(public.data_dir)) as db:
        for url in PAIR['urls']:
            cid, = _record(db, PAIR, url, rules=True)
            rid, content = db.execute('SELECT receipt_id,content_hash FROM claims WHERE claim_id=?', (cid,)).fetchone()
            later = (NOW + timedelta(minutes=10)).isoformat()
            db.execute("""INSERT INTO reconfirm_attempts(claim_id,receipt_id,run_id,started_at,outcome,
                       lease_until,retry_at,finished_at) VALUES (?,?,'fixture',?,?,?,?,?)""",
                       (cid, rid, SEEN.isoformat(), 'reserved' if url == reserved else 'failed',
                        later if url == reserved else None, later if url == waiting else None,
                        NOW.isoformat() if url == waiting else None))
            db.commit()
            store.remember_web_target_observation(db, url, 'pending_extraction', content_hash=content,
                                                  observed_at=SEEN.isoformat())
    detail = _explain(public)
    assert detail['rules_backlog'] == {'reserved': 1, 'retry_pending': 1}
    for url, state in ((reserved, 'reserved'), (waiting, 'retry_pending')):
        row = _row(detail, url)
        assert row['latest_fetch'] == 'pending_extraction' and row['latest_receipt'] == 'rules_only'
        assert row['claims'][0]['model_state'] == row['primary_result'] == state
    assert _row(detail, reserved)['claims'][0]['latest_attempt'] == 'reserved'
    expired = _explain(public, NOW + timedelta(minutes=11))
    assert _row(expired, reserved)['claims'][0]['model_state'] == 'awaiting_model'


@pytest.mark.parametrize('reason,start,finish', [
    (None, 1, None), ('value_mismatch', -1, 2), ('source_changed', -1, 2),
    ('source_changed', -1, -2), ('source_changed', -1, None), ('value_mismatch', 0, 0),
])
def test_only_attempts_valid_at_report_time_enter_backlog(public, reason, start, finish):
    _stores(public, PAIR)
    with closing(collector(public.data_dir)) as db, db:
        for url in PAIR['urls']:
            _record(db, PAIR, url, rules=True)
        start_at = NOW + timedelta(minutes=start)
        for claim in list(store.reconfirm_candidates(db, 'default', start_at)):
            (attempt, selected), = store.reserve_reconfirm(db, [claim], 'fixture',
                                                          start_at if claim['requested_url'] == URL else NOW, 1)
            if claim['requested_url'] == URL and reason:
                store.finish_reconfirm(db, attempt, selected, reason, NOW + timedelta(minutes=finish or 0),
                                       NOW + timedelta(hours=1))
                if finish is None:
                    db.execute('UPDATE reconfirm_attempts SET finished_at=NULL WHERE attempt_id=?', (attempt,))
                    db.commit()
    detail = _explain(public)
    assert _row(detail, OTHER)['primary_result'] == 'reserved'
    item, = _row(detail)['claims']
    if finish == 0:
        assert detail['state'] == 'ok'
        assert item['model_state'] == item['latest_attempt'] == reason
        assert detail['rules_backlog'] == {'reserved': 1, reason: 1}
    else:
        assert item['model_state'] == item['latest_attempt'] == _row(detail)['primary_result'] == 'unknown'
        assert detail['state'] == 'partial' and detail['inputs']['reconfirmation'] == 'unknown'
        assert detail['rules_backlog'] == {'reserved': 1}


@pytest.mark.parametrize('offset', [0, 1])
def test_rule_confirmation_must_be_complete_as_of_report(public, offset):
    _stores(public, TARGET)
    with closing(collector(public.data_dir)) as db:
        _record(db, rules=True)
        start = NOW - timedelta(minutes=1)
        candidates = list(store.reconfirm_candidates(db, 'default', start))
        (attempt, claim), = store.reserve_reconfirm(db, candidates, 'fixture', start, 1)
        store.finish_reconfirm(db, attempt, claim, None, NOW + timedelta(seconds=offset), None)
        assert store.read_claims(db)[0]['model_confirmed']
    result = _explain(public)
    item, = _row(result)['claims']
    confirmed = offset == 0
    assert item['model_state'] == ('confirmed' if confirmed else 'unknown')
    assert item['direct_evidence'] is item['current_official'] is confirmed
    assert result['counts']['current_official_candidates'] == result['counts']['linked_fields'] == int(confirmed)
    assert result['approved_evidence'].get('current', 0) == int(confirmed)
    assert bool(_slug(result)['stored_coverage']['direct_claims']) is confirmed
    if not confirmed:
        assert _row(result)['primary_result'] == 'unknown' and result['state'] == 'partial'
        assert not result['rules_backlog'] and item['latest_attempt'] == 'unknown'


@pytest.mark.parametrize('mutation,expected', [
    ("venue_id='another'", 'identity_conflict'),
    ("content_hash=lower(hex(zeroblob(32)))", 'without_direct_evidence'),
    ("authorization_json=NULL", 'authorization_changed'),
    ("final_url=source_url || '/other'", 'url_mismatch'),
    ("hash_version='obsolete'", 'without_direct_evidence'),
])
def test_invalid_latest_receipt_cannot_resurrect_prior(public, mutation, expected):
    _stores(public, TARGET)
    with closing(collector(public.data_dir)) as db, db:
        _record(db)
        _record(db, tag='new')
        db.execute('UPDATE receipts SET ' + mutation + ' WHERE rowid=(SELECT max(rowid) FROM receipts)')
    result = _explain(public)
    row = _row(result)
    assert expected in row['reasons']
    assert row['direct_claims'] == result['counts']['linked_fields'] == 0


def test_url_removal_invalidates_sibling_evidence_until_recollected(public):
    _stores(public, PAIR)
    with closing(collector(public.data_dir)) as db:
        _record(db, PAIR)
    assert _explain(public)['counts']['current_official_candidates'] == 1
    save_targets(public.data_dir / 'web_targets.json', [TARGET])
    result = _explain(public)
    assert result['state'] == 'partial' and result['audit']['current_official_urls'] == 1
    assert _row(result, OTHER)['primary_result'] == 'url_not_authorized'
    assert _row(result)['audit_reason'] == 'ok' and 'authorization_changed' in _row(result)['reasons']
    assert _row(result)['stored_binding'] and not _row(result)['assessed_binding']
    assert result['totals']['current_official'] == result['counts']['linked_fields'] == 0
    with closing(collector(public.data_dir)) as db:
        _record(db, at=NOW, tag='rechecked')
    updated = _explain(public)
    assert updated['totals']['current_official'] == updated['counts']['linked_fields'] == 1


@pytest.mark.parametrize('age,linked', [(timedelta(days=90), 1), (timedelta(days=90, seconds=1), 0),
                                         (timedelta(seconds=-1), 0)])
def test_evidence_seconds_and_builder_calendar_days(public, age, linked):
    _stores(public, TARGET)
    with closing(collector(public.data_dir)) as db:
        _record(db, at=NOW-age)
    result = _explain(public)
    assert result['counts']['linked_fields'] == linked
    assert _row(result)['direct_claims'] == linked
    if age < timedelta():
        assert _row(result)['claims'][0]['model_state'] == 'unknown'
    assert _slug(result, 'fixture')['checks']['price']['days'] == 90
    assert _slug(result, 'fixture')['checks']['price']['state'] == 'due_soon'
    assert _slug(result)['checks']['venue']['state'] == 'stale'


def test_approval_duplicates_preserve_left_join_and_primary_units(public):
    _stores(public, PAIR)
    _policy(public, [_approve(PAIR, URL), _approve(PAIR, URL + '/'), _approve(PAIR, OTHER)])
    hours = {'field': 'hours', 'quote': '영업시간 09:00-17:00', 'value': {'hours': '09:00-17:00'}}
    with closing(collector(public.data_dir)) as db:
        _record(db, PAIR, extra=[hours])
        _record(db, PAIR, OTHER, empty=True)
    result = _explain(public)
    counts = result['counts']
    assert (counts['approval_rows'], counts['distinct_urls'], counts['distinct_venues']) == (3, 2, 1)
    assert (counts['approval_sql_rows'], counts['matched_receipt_rows'], counts['matched_claim_rows']) == (5, 2, 2)
    assert result['primary_counts']['by_approval'] == {'duplicate_source_url': 2, 'empty_extraction': 1}
    assert counts['linked_fields'] == 0


def test_published_mapping_identity_and_twin_duplicates(public):
    other = _branch(2)
    _stores(public, TARGET, other)
    _map(public, ({**TARGET, 'venue_key': 'wrong'}, 'sample'), (other, 'fixture'))
    detail = _explain(public)
    assert _row(detail)['primary_result'] == _slug(detail)['primary_result'] == 'identity_conflict'
    assert _slug(detail)['approval_indices'] == []
    _map(public, (TARGET, 'sample'), ({**other, 'venue_key': TARGET['venue_key']}, 'fixture'))
    assert _row(_explain(public))['primary_result'] == 'identity_conflict'
    _map(public, (TARGET, 'sample'), (other, 'fixture'))
    with closing(sqlite3.connect(public.twin_dir / 'twin.sqlite3')) as db, db:
        db.execute("INSERT INTO entities VALUES ('shared','branch')")
        db.executemany("INSERT INTO candidate_branches VALUES (?,'shared')",
                       [('active:' + t['venue_key'],) for t in (TARGET, other)])
    assert _row(_explain(public))['primary_result'] == 'duplicate_twin_branch'


@pytest.mark.parametrize('broken,expected', [('absent', 'missing'), ('schema', 'incompatible'),
                                             ('transition', 'snapshot_unavailable'), ('timeout', 'snapshot_unavailable')])
def test_collector_unavailable_does_not_invent_a_gap(public, broken, expected, monkeypatch):
    _stores(public, TARGET)
    path = public.data_dir / 'collector.sqlite3'
    if broken == 'absent':
        path.unlink()
    elif broken == 'schema':
        with closing(sqlite3.connect(path)) as db:
            db.execute('DROP TABLE web_target_observations')
    elif broken == 'transition':
        path.with_name(path.name + '-wal').touch()
    else:
        def unavailable(*args, **kwargs):
            raise sqlite3.OperationalError('snapshot_timeout')
        monkeypatch.setattr(policy_audit, 'ledger', unavailable)
    result = _explain(public)
    assert result['state'] == 'partial' and result['inputs']['collector'] == expected
    assert result['counts']['approval_sql_rows'] is None and result['counts']['linked_venues'] is None
    assert _row(result)['approved_evidence_state'] == _row(result)['primary_result'] == 'unknown'
    assert result['counts']['published_slugs'] == 2
    if broken in ('timeout', 'transition'):
        assert policy_audit.diagnose(public, clock=FakeClock(NOW))['reason'] == 'snapshot_unavailable'


def test_available_inputs_stay_usable_when_one_store_is_missing(public):
    _stores(public, TARGET)
    with closing(collector(public.data_dir)) as db:
        _record(db)
    (public.twin_dir / 'twin.sqlite3').unlink()
    result = _explain(public)
    assert result['inputs']['twin'] == 'missing' and _slug(result)['twin_mapped'] is None
    (public.active_dir / 'collect-runtime.sqlite3').unlink()
    result = _explain(public)
    assert result['inputs']['runtime'] == 'missing' and result['counts']['current_official_candidates'] == 1
    (public.active_dir / 'active.sqlite3').unlink()
    result = _explain(public)
    assert result['inputs']['inventory'] == 'inventory_unavailable'
    assert result['counts']['current_official_candidates'] is None
    assert _row(result)['current_authorization'] is None and 'target_removed' not in _row(result)['reasons']
    (public.data_dir / 'site_slug_map.json').write_text('invalid')
    result = _explain(public)
    assert result['inputs']['mapping'] == 'invalid' and result['counts']['mapped_published_venues'] is None


@pytest.mark.parametrize('failure', ['invalid_mapping', 'missing_mapping', 'incompatible_twin', 'missing_twin'])
@pytest.mark.parametrize('rules', [False, True])
def test_gap_only_grant_is_unknown_if_finder_inputs_fail(public, failure, rules):
    _stores(public, TARGET)
    save_targets(public.data_dir / 'web_targets.json', [])
    derived, = gaps.current_inventory(public, now=NOW)['authorization']
    with closing(collector(public.data_dir)) as db:
        _record(db, derived, rules=rules)
    assert _row(_explain(public))['current_authorization'] is True
    mapping = public.data_dir / 'site_slug_map.json'
    twin = public.twin_dir / 'twin.sqlite3'
    if failure == 'invalid_mapping':
        mapping.write_text('{')
    elif failure == 'missing_mapping':
        mapping.unlink()
    elif failure == 'incompatible_twin':
        with closing(sqlite3.connect(twin)) as db:
            db.execute('DROP TABLE entities')
    else:
        twin.unlink()
    result = _explain(public)
    row = _row(result)
    assert result['state'] == 'partial' and result['counts']['matched_receipt_rows'] == 1
    assert row['stored_binding'] is True and row['assessed_binding'] is None
    assert row['current_authorization'] is None and row['audit_reason'] == 'unknown'
    assert row['approved_evidence_state'] == row['primary_result'] == 'unknown'
    assert 'target_removed' not in json.dumps(result) and 'binding_revoked' not in json.dumps(result)
    assert _slug(result)['current_target'] is None
    assert _slug(result)['primary_result'] == 'unknown'


def test_incomplete_finder_inputs_can_change_a_surviving_manual_grant(public):
    _stores(public, TARGET)
    save_targets(public.data_dir / 'web_targets.json', [{**TARGET, 'urls': [OTHER]}])
    target, = gaps.current_inventory(public, now=NOW)['authorization']
    assert set(target['official_urls']) == {URL, OTHER}
    _policy(public, [_approve(target, OTHER)])
    with closing(collector(public.data_dir)) as db:
        _record(db, target, OTHER)
    assert _explain(public)['counts']['linked_fields'] == 1
    (public.twin_dir / 'twin.sqlite3').unlink()
    detail = _explain(public)
    row = _row(detail, OTHER)
    assert row['primary_result'] == row['approved_evidence_state'] == 'unknown'
    assert row['stored_binding'] and row['assessed_binding'] is None
    assert 'authorization_changed' not in row['reasons'] and 'binding_revoked' not in row['reasons']
    assert detail['counts']['current_official_candidates'] is None


def test_incomplete_inventory_cannot_revoke_older_rules_claim(public):
    _stores(public, TARGET)
    manual = {**TARGET, 'urls': [OTHER]}
    save_targets(public.data_dir / 'web_targets.json', [manual])
    combined, = gaps.current_inventory(public, now=NOW)['authorization']
    _policy(public, [_approve(manual, OTHER)])
    with closing(collector(public.data_dir)) as db:
        _record(db, combined, OTHER, rules=True)
        _record(db, manual, OTHER, at=NOW, tag='later')
    (public.twin_dir / 'twin.sqlite3').unlink()
    detail = _explain(public)
    row = _row(detail, OTHER)
    earlier, = (claim for claim in row['claims'] if not claim['latest'])
    assert earlier['model_state'] == 'unknown'
    assert 'binding_revoked' not in json.dumps(detail)
    assert row['latest_receipt'] == 'applied'


def test_explain_cli_is_opt_in_offline_and_preserves_exit_contracts(public, monkeypatch, capsys):
    from hanset_active.cli import main
    from hanset_active.collect import private_io, reconfirm
    import socket
    _stores(public, TARGET)
    with closing(collector(public.data_dir)) as db:
        _record(db)
    monkeypatch.setenv('HANSET_IG_DIR', str(public.data_dir))
    monkeypatch.setenv('HANSET_TWIN_DIR', str(public.twin_dir))
    monkeypatch.setattr(gaps, 'kst_now', lambda: NOW)
    monkeypatch.setattr(policy_audit, 'kst_now', lambda *args: NOW)

    def forbidden(*args, **kwargs):
        pytest.fail('unexpected side effect')

    for module, name in ((socket.socket, 'connect'), (store, 'connect'), (runtime, 'connect'),
                         (private_io, 'lock'), (reconfirm, 'run'), (ground, 'qwen_key'), (ground, '_datago_key'),
                         (gaps.ops_health.Outbox, 'expose'), (gaps.ops_health, 'health')):
        monkeypatch.setattr(module, name, forbidden)

    def command(*args, code=0):
        before = _files(public.data_dir.parent)
        assert main(['--data-dir', str(public.active_dir), 'collect', *args]) == code
        captured = capsys.readouterr()
        assert not captured.err
        assert not any(t in captured.out for t in (str(public.data_dir), URL, TARGET['venue_key'], 'https://'))
        assert before == _files(public.data_dir.parent)
        return json.loads(captured.out)

    legacy = command('gaps', '--published', '--json')
    assert 'explain' not in legacy
    current = command('gaps', '--published', '--explain', '--json')
    assert current.pop('explain')['state'] == 'ok'
    assert legacy == current
    other = _branch(3)
    _policy(public, [_approve(TARGET, URL), _approve(other, other['urls'][0])])
    _map(public, (TARGET, 'sample'), (other, 'fixture'))
    assert command('policy', 'audit', '--dry-run', code=2)['reason'] == 'policy_review_required'
    result = command('gaps', '--published', '--explain', '--json')['explain']
    assert result['state'] == 'partial' and result['counts']['linked_fields'] == 1
    assert _slug(result, 'fixture')['primary_result'] == 'target_removed'
    _map(public, (TARGET, 'sample'))
    removed = _row(_explain(public), other['urls'][0])
    assert removed['primary_result'] == 'unmapped' and 'target_removed' in removed['reasons']
    (public.data_dir / 'collector.sqlite3-wal').touch()
    assert command('policy', 'diagnose', '--dry-run', code=2)['reason'] == 'snapshot_unavailable'
    partial = command('gaps', '--published', '--explain', '--json')['explain']
    assert partial['state'] == 'partial' and partial['inputs']['collector'] == 'snapshot_unavailable'
    (gaps._builder().ROOT / 'content/venues.json').write_text('{')
    assert command('gaps', '--published', '--explain', '--json', code=2) == {
        'state': 'error', 'reason': 'diagnostic_input_unavailable'}


def test_scope_and_raw_slot_comparison(public):
    _stores(public, TARGET)
    _map(public, (TARGET, 'fixture'))
    with closing(collector(public.data_dir)) as db:
        _record(db, amount=18000, detected=True)
    result = _explain(public)
    field, = _row(result)['fields']
    assert field['observation_state'] == 'first'
    assert field['displayability'] == 'eligible' and field['public_comparison'] == 'same'
    assert field['primary_result'] == 'same_public_value'
    assert field['public_checked_on'] == '2026-09-21'
    site = gaps._builder()
    v = next(v for v in site.load(TODAY)[0] if v['slug'] == 'fixture')
    assert not gaps._projection().regular_slot('price_day_pass', {'ticket': 'day_pass'}, v['c'], v)
    path = site.ROOT / 'content/venues_en.json'
    en = json.loads(path.read_bytes())
    en['fixture']['facts'][0][1] = '{price} (weekdays only)'
    _json(path, en)
    result = _explain(public)
    field, = _row(result)['fields']
    assert field['observation_state'] == 'first'
    assert field['primary_result'] == 'not_displayable'
    assert result['counts']['linked_fields'] == 0


@pytest.mark.parametrize('mode', ['bootstrap', 'rebaseline', 'repeat', 'unprocessed', 'first'])
def test_first_observation_requires_processed_history(public, mode):
    _stores(public, TARGET)
    with closing(collector(public.data_dir)) as db:
        _record(db, detected=mode != 'bootstrap')
        if mode == 'bootstrap':
            changes.bootstrap_baselines(db, [TARGET])
        elif mode == 'rebaseline':
            changes.rebaseline(db, [TARGET])
        elif mode in ('repeat', 'unprocessed'):
            claim, = store.read_claims(db)
            row = {**TARGET, 'url': URL, 'final_url': URL, 'seen_at': NOW.isoformat(),
                   'content_hash': claim['content_hash'], 'source_authorization': source_authorization(TARGET, URL)}
            changes.insert_observation(db, row, [claim])
            if mode == 'repeat':
                changes.process_pending(db, [TARGET])
    result = _explain(public)
    field, = _row(result)['fields']
    assert field['public_comparison'] == 'not_displayed'
    if mode == 'first':
        assert field['primary_result'] == 'first_observation'
        assert _slug(result)['first_evidence_review'] == ['price']
    elif mode == 'repeat':
        assert field['primary_result'] == 'same_prior_value'
        assert field['observation_state'] == 'repeat'
    else:
        assert field['observation_state'] == field['prior_comparison'] == 'unknown'


def test_refresh_of_bootstrap_claim_is_not_first_observation(public):
    _stores(public, TARGET)
    with closing(collector(public.data_dir)) as db:
        _record(db, facts_only=True)
        changes.bootstrap_baselines(db, [TARGET])
        assert db.execute('SELECT value_kind FROM web_change_baselines').fetchone()[0] == 'bootstrap_claim'
        _record(db, at=NOW, facts_only=True, refresh=True)
        claim, = store.read_claims(db)
        assert claim['seen_at'] == NOW.isoformat()
        row = {**TARGET, 'url': URL, 'seen_at': NOW.isoformat(), 'content_hash': claim['content_hash'],
               'source_authorization': source_authorization(TARGET, URL)}
        assert changes.insert_observation(db, row, [claim])
        assert changes.process_pending(db, [TARGET])['processed'] == 1
    result = _explain(public)
    field, = _row(result)['fields']
    assert field['observation_state'] == field['prior_comparison'] == 'unknown'
    assert 'first_observation' not in _slug(result)['reasons']
    assert result['counts']['linked_fields'] == 1


@pytest.mark.parametrize('at', [SEEN, NOW])
def test_bootstrap_uses_current_grant_for_older_claims(public, at):
    _stores(public, TARGET)
    with closing(collector(public.data_dir)) as db:
        _record(db, TARGET, tag='before', at=at)
        changes.bootstrap_baselines(db, [TARGET])
        assert db.execute('SELECT value_kind,target_fingerprint FROM web_change_baselines').fetchone()[:] == (
            'bootstrap_claim', source_authorization(TARGET, URL)['target_fingerprint'])
        _record(db, at=NOW, detected=True)
    detail = _explain(public)
    field, = _row(detail)['fields']
    assert field['linked'] and field['prior_comparison'] == field['observation_state'] == 'unknown'
    assert 'first_observation' not in _slug(detail)['reasons']


def _held_observation(db, *, field='price_day_pass', reason='unsafe_evidence', url=None):
    """Mark an existing observation as held with a redacted, linked reason."""
    from hanset_active.collect.normalize import stable_json
    from hanset_active.util.source_policy import POLICY_VERSION
    item = {'field': field, 'reason': reason}
    key = store.digest(stable_json(item))
    for observation_id, requested_url in db.execute('SELECT observation_id, requested_url '
                                                    'FROM web_change_observations'):
        if url is not None and requested_url != url:
            continue
        claim = db.execute('SELECT claim_id, receipt_id FROM claims WHERE field=? AND source_url=?',
                           (field, requested_url)).fetchone()
        if not claim:
            continue
        db.execute('UPDATE web_change_observations SET values_json=? WHERE observation_id=?',
                   (json.dumps([item]), observation_id))
        db.execute('DELETE FROM web_change_evidence WHERE observation_id=?', (observation_id,))
        db.execute('INSERT OR IGNORE INTO web_change_evidence VALUES (?,?,?,?,?,?)',
                   (observation_id, claim['receipt_id'], claim['claim_id'], 'default', key, POLICY_VERSION))
    db.commit()


@pytest.mark.parametrize('blocker', ['condition_conflict', 'evidence_hold', None])
@pytest.mark.parametrize('failure', ['outdated', 'invalid_generation', 'missing_events', 'missing_metadata'])
def test_history_failure_does_not_clear_vetoes(public, blocker, failure):
    from scripts import auto_publish as publisher
    _stores(public, PAIR)
    _policy(public, [_approve(PAIR, URL)])
    with closing(collector(public.data_dir)) as db, db:
        _record(db, PAIR, detected=True)
        if blocker == 'condition_conflict':
            publisher.synthetic_observation(db, {**PAIR, 'urls': [OTHER], 'official_urls': PAIR['urls']},
                                            NOW, {'ticket': 'day_pass', 'scope': 'unspecified', 'amount': 21000})
        if blocker == 'evidence_hold':
            _held_observation(db)
    before = _explain(public)
    assert before['counts']['linked_fields'] == int(blocker is None)
    assert _row(before)['primary_result'] == (blocker or 'first_observation')
    with closing(collector(public.data_dir)) as db, db:
        if failure == 'missing_events':
            db.execute('DROP TABLE web_change_events')
        elif failure == 'missing_metadata':
            db.execute('DROP TABLE web_change_metadata')
        else:
            changes.put_meta(db, 'detector_version' if failure == 'outdated' else 'rebaseline_generation', 'invalid')
    detail = _explain(public)
    assert detail['counts']['matched_receipt_rows'] == 1
    field, = _row(detail)['fields']
    assert detail['counts']['linked_fields'] == 0 and not field['linked']
    assert field['primary_result'] == _slug(detail)['primary_result'] == (blocker or 'unknown')
    assert detail['state'] == 'partial'


def test_concurrent_conflict_and_hold_survive_failed_history_load(public):
    from scripts import auto_publish as publisher
    _stores(public, PAIR)
    _policy(public, [_approve(PAIR, URL)])
    with closing(collector(public.data_dir)) as db, db:
        _record(db, PAIR, detected=True)
        publisher.synthetic_observation(db, {**PAIR, 'urls': [OTHER], 'official_urls': PAIR['urls']},
                                        NOW, {'ticket': 'day_pass', 'scope': 'unspecified', 'amount': 21000})
        _held_observation(db, url=URL)
        changes.put_meta(db, 'rebaseline_generation', 'invalid')
    detail = _explain(public)
    assert _row(detail)['fields'][0]['conflict']
    for row in (_row(detail), _slug(detail), _row(detail)['fields'][0]):
        assert row['primary_result'] == 'condition_conflict'
        assert 'evidence_hold' in row['reasons']
    assert detail['counts']['linked_fields'] == 0


def test_missing_change_observations_prevents_attribution_but_retains_receipts(public):
    _stores(public, PAIR)
    with closing(collector(public.data_dir)) as db, db:
        _record(db, PAIR)
        store.remember_web_target_observation(db, URL, 'empty_body', observed_at=NOW.isoformat())
        db.execute('DROP TABLE web_change_observations')
    detail = _explain(public)
    assert detail['inputs']['baselines'] == 'incompatible'
    assert detail['counts']['matched_receipt_rows'] == 1 and detail['counts']['linked_fields'] == 0
    assert _row(detail)['latest_fetch'] == 'unknown'
    assert _row(detail, OTHER)['primary_result'] == 'unknown'


@pytest.mark.parametrize('mode', ['conflict', 'weekday', 'ticket'])
def test_exact_qualifiers_and_same_scope_conflicts(public, mode):
    _stores(public, PAIR)
    with closing(collector(public.data_dir)) as db:
        _record(db, PAIR)
        extra = {'conflict': {}, 'weekday': {'scope': 'weekday'}, 'ticket': {'ticket': 'drop_in'}}[mode]
        _record(db, PAIR, OTHER, amount=21000 if mode == 'conflict' else 20000, qualifiers=extra, detected=True)
    result = _explain(public)
    a, b = (_row(result, url)['fields'][0] for url in PAIR['urls'])
    assert (a['condition_ref'] == b['condition_ref']) == (mode == 'conflict')
    if mode == 'conflict':
        assert a['primary_result'] == b['primary_result'] == 'condition_conflict'
        assert not result['counts']['linked_fields']
    else:
        assert b['primary_result'] == 'not_displayable' and b['observation_state'] == 'first'
        assert a['linked'] and result['counts']['linked_fields'] == 1


def test_parent_approval_cannot_authorize_child_or_sunday(public):
    _stores(public, TARGET)
    hours = {'field': 'hours', 'quote': '영업시간 09:00-17:00', 'value': {'hours': '09:00-17:00'}}
    with closing(collector(public.data_dir)) as db:
        _record(db, url=OTHER, parent=URL)
        _record(db, extra=[hours])
    result = _explain(public)
    assert result['counts']['matched_receipt_rows'] == 1
    assert _slug(result)['stored_coverage']['subpages_for_review'] == 1
    assert {r['public_field'] for r in _slug(result)['fields']} == {'price', 'hours'}
    assert 'sunday' in _slug(result)['missing_fields']
    _policy(public, [_approve(TARGET, OTHER)])
    assert 'url_mismatch' in _row(_explain(public), OTHER)['reasons']


def test_off_plan_authorization_uses_complete_inventory(public, monkeypatch):
    _stores(public, TARGET)
    with closing(collector(public.data_dir)) as db:
        _record(db)
    original = gaps.current_inventory

    def large_inventory(*args, **kwargs):
        data = original(*args, **kwargs)
        others = [{**_branch(i), 'official_urls': _branch(i)['urls']} for i in range(100)]
        data['authorization'] = others + data['authorization']
        data['targets'] = others
        return data

    monkeypatch.setattr(gaps, 'current_inventory', large_inventory)
    assert _explain(public)['counts']['linked_venues'] == 1


def _synthetic_before(db, target, at, value, *, field='price_day_pass'):
    """Create a pre-change observation without leaving a competing claim behind.

    synthetic_observation() persists the claim in the current pipeline. A later
    observation of the same field/qualifier must not be read by assess() as a
    same-source value conflict, so supersede the pre-change claim (keeping its
    evidence link live for the baseline and the change event) once its baseline
    has already been derived.
    """
    from scripts import auto_publish as publisher
    fingerprint = publisher.rm.digest(publisher.rm.canonical(value))
    publisher.synthetic_observation(db, target, at, value, field=field)
    for claim_id, receipt_id in db.execute(
            "SELECT claim_id, receipt_id FROM claims WHERE content_hash=?", (fingerprint,)):
        db.execute("""INSERT INTO claim_reconciliations (claim_id, disposition, at, source_receipt_id, extractor)
                      VALUES (?, 'superseded', ?, ?, 'model')""", (claim_id, at.isoformat(), receipt_id))
    db.commit()


def _mixed_request(public, *, second_price=False):
    from hanset_active.collect import change_feeds
    from scripts import auto_publish as publisher
    target = PAIR if second_price else TARGET
    _stores(public, target)
    outbox = publisher.Outbox(public.data_dir.parent)
    earlier = SEEN - timedelta(days=1)
    extra = [{'field': 'hours', 'quote': '영업시간 09:00-17:00', 'value': {'hours': '09:00-17:00'}},
             {'field': 'closures', 'quote': '매주 월요일 휴무', 'value': '매주 월요일 휴무'}]
    with closing(collector(public.data_dir)) as db:
        before = {'amount': 15000, 'ticket': 'day_pass', 'scope': 'unspecified'}
        _synthetic_before(db, target, earlier, before)
        _synthetic_before(db, target, earlier, {'hours': '09:00-18:00', 'scope': 'unspecified'},
                          field='hours')
        _synthetic_before(db, target, earlier, '매주 화요일 휴무', field='closures')
        _record(db, target, extra=extra, detected=True)
        if second_price:
            # Introduce the second source after the first transition. If
            # both old baselines coexist, that transition has a conflict.
            source = {**target, 'urls': [OTHER], 'official_urls': target['urls']}
            _synthetic_before(db, source, SEEN, before)
            _record(db, target, OTHER, at=SEEN + timedelta(minutes=1), detected=True)
        ids = {field if url == URL else 'second_price': cid for field, url, cid in db.execute(
            'SELECT field,requested_url,change_id FROM web_change_events')}
        assert len(ids) == (4 if second_price else 3)
        result = change_feeds.export_changes(db, public.data_dir)
        request = outbox.prepare(public.data_dir, result, SEEN)
        assert len(request['change_ids']) == len(ids)
        outbox.expose(request)
    return outbox, request, ids


def _deployed_batch(public, outbox, request, ids, *, damage=None):
    from scripts import auto_publish as publisher
    rm = publisher.rm
    site = gaps._builder()
    at = ((SEEN if damage == 'premature' else NOW) - timedelta(hours=1)).isoformat()
    # Only the day pass reached a managed slot. The other two changes are
    # present in the same generation and receive the very same batch receipt.
    price = ids['price_day_pass']
    applied = {price, ids.get('second_price', price)}
    book = publisher.make_ledger({'schema_version': 1, 'changes': {}}, [request],
                                 applied, {ids['closures']}, 'deployed', at)
    record = {'value': site.won('20000'), 'source_kind': 'official_page',
              'source_url': URL, 'checked_on': SEEN.date().isoformat()}
    fact = [['요금', '{price}'], ['Price', '{price}']]
    for name, key, i in (('venues', 'Example Sauna', 0), ('venues_en', 'sample', 1)):
        path = site.ROOT / 'content' / (name + '.json')
        data = json.loads(path.read_bytes())
        data[key]['facts'] = [fact[i]]
        if i == 0:
            data[key]['price_hours_evidence'] = {'Price': record}
        _json(path, data)
    csv = site.DATA / 'saunas.csv'
    csv.write_text(csv.read_text().replace('24000', '20000'))
    slot = {'slug': 'sample', 'field': 'price_day_pass', 'key': 'Price', 'change_ids': sorted(applied),
            'applied': {'fact': fact, 'amount': '20000', 'evidence': record},
            'base': {'fact': None, 'amount': '24000', 'evidence': None}}
    artifact = {'sha256': rm.digest(b'fixture'), 'bytes': 7}
    empty = {'sha256': rm.digest(b''), 'bytes': 0}
    detail = empty if damage in ('empty_detail', 'original_empty_detail') else artifact
    manifest = rm.manifest_for({'index.html': artifact, 'finder/sample/index.html': detail}, rm.data_hash(site.DATA))
    if damage == 'ledger':
        book['changes'][price]['generation'] = '1' * 64
    if damage == 'second_generation':
        book['changes'][ids['second_price']]['generation'] = '1' * 64
    if damage == 'slot':
        slot['change_ids'] = [ids['hours']]
    if damage in ('extra_no_change', 'extra_other_field', 'extra_missing'):
        slot['change_ids'] = sorted([price, '4' * 64 if damage == 'extra_missing' else ids['hours']])
        if damage == 'extra_other_field':
            book['changes'][ids['hours']]['disposition'] = 'deployed'
    if damage == 'applied':
        slot['applied']['amount'] = '24000'
    if damage == 'manifest':
        manifest['applied_data_sha256'] = '2' * 64
    release = {'schema_version': 1, 'manifest': manifest, 'ledger': book, 'inputs': {},
               'managed_slots': [slot], 'created_at': at}
    journal_damage = damage.removeprefix('original_') if damage else None
    if journal_damage in ('journal', 'wrong_csv', 'wrong_evidence', 'wrong_fact', 'wrong_confidence', 'unpublished'):
        for path in (csv, site.ROOT / 'content/venues.json', site.ROOT / 'content/venues_en.json'):
            content = path.read_text()
            if path == csv and journal_damage == 'wrong_csv':
                content = content.replace('20000', '24000')
            if path == csv and journal_damage == 'wrong_confidence':
                content = content.replace('high official,20000', 'pending,20000')
            if path.name == 'venues.json' and journal_damage == 'unpublished':
                values = json.loads(content)
                values['Example Sauna']['published'] = False
                content = json.dumps(values)
            if path.name == 'venues.json' and journal_damage == 'wrong_evidence':
                content = content.replace('2026-12-19', '2026-12-18')
            if path.name == 'venues_en.json' and journal_damage == 'wrong_fact':
                content = content.replace('{price}', 'Pending')
            release['inputs'][path.relative_to(site.DATA).as_posix()] = {
                'before': rm.digest(b'before'), 'after': rm.digest(content.encode()), 'text': content}
    rid = rm.digest(rm.canonical(release))
    _json(outbox.root / 'releases' / rid / 'release.json', release)
    _json(outbox.root / 'ledger.json', book)
    current = rid
    if damage in ('carried', 'withdrawn') or (damage and damage.startswith('original_')):
        newer = {**release, 'created_at': NOW.isoformat(), 'managed_slots': [] if damage == 'withdrawn' else [slot]}
        newer['inputs'] = {}
        newer['manifest'] = rm.manifest_for({'index.html': artifact, 'finder/sample/index.html': artifact},
                                            rm.data_hash(site.DATA))
        current = rm.digest(rm.canonical(newer))
        _json(outbox.root / 'releases' / current / 'release.json', newer)
    _json(outbox.root / 'last-deployed.json', {'schema_version': 1, 'release_id': current})
    attempt = 'a' * 32
    bound = publisher.receipt_binding(rid, manifest)
    folder = outbox.root / 'attempts' / attempt
    _json(folder / 'upload-started.json', {**bound, 'outcome': 'upload_started'})
    if damage != 'upload':
        _json(folder / 'confirmed.json', {**bound, 'outcome': 'confirmed'})
    _json(outbox.receipts / at[:10] / request['request_id'] / 'attempt-deployed.json',
          {'schema_version': 1, 'request_id': request['request_id'], 'generation_digest': request['generation_digest'],
           'status': 'deployed', 'completed_at': at, 'recorded_at': at, 'deployment_attempt_id': attempt,
           'release_id': '3' * 64 if damage == 'release' else rid})
    if damage == 'pending':
        _json(outbox.root / 'pending.json', {'schema_version': 1, 'phase': 'waiting', 'attempt': 'b' * 32,
                                            'release_id': rid, 'previous_id': rid, 'requests': [request]})


@pytest.mark.parametrize('damage', [None, 'carried', 'withdrawn', 'ledger', 'slot', 'applied', 'manifest',
                                    'extra_no_change', 'extra_other_field', 'extra_missing',
                                    'empty_detail', 'original_empty_detail', 'journal', 'wrong_csv',
                                    'original_wrong_csv', 'wrong_evidence', 'wrong_fact', 'wrong_confidence',
                                    'original_journal', 'original_wrong_confidence', 'original_unpublished',
                                    'release', 'upload', 'pending', 'premature'])
def test_publication_requires_per_change_proof(public, damage):
    outbox, request, ids = _mixed_request(public)
    _deployed_batch(public, outbox, request, ids, damage=damage)
    detail = _explain(public)
    fields = {f['field']: f for f in _row(detail)['fields']}
    price = fields['price_day_pass']
    assert price['public_comparison'] == 'same'
    if damage in (None, 'carried', 'journal', 'original_journal'):
        assert price['publication_state'] == price['primary_result'] == 'reflected'
        assert _row(detail)['primary_result'] == 'reflected'
        assert fields['closures']['publication_state'] == 'superseded'
        assert fields['hours']['publication_state'] == 'no_change'
        assert detail['counts']['reflected_fields'] == 1
    else:
        assert price['publication_state'] == 'unknown'
        assert detail['counts']['reflected_fields'] == 0
    assert detail['publication']['remote'] == 'unknown'


@pytest.mark.parametrize('damage', [None, 'second_generation'])
def test_all_applied_sources_of_one_slot_must_match_their_requests(public, damage):
    outbox, request, ids = _mixed_request(public, second_price=True)
    _deployed_batch(public, outbox, request, ids, damage=damage)
    detail = _explain(public)
    assert detail['counts']['linked_venues'] == 1
    assert detail['counts']['reflected_fields'] == int(damage is None)
    price = next(f for f in _row(detail)['fields'] if f['public_field'] == 'price')
    assert price['publication_state'] == ('reflected' if damage is None else 'unknown')


@pytest.mark.parametrize('source_urls', [URL + '/suffix', [URL + '/suffix'], {URL: True}, [URL, None], [URL, '']])
def test_publication_needs_exact_url_in_a_list_even_with_valid_generation(public, monkeypatch, source_urls):
    from hanset_active.collect import change_feeds
    from scripts import auto_publish as publisher
    encode = change_feeds.canonical_bytes

    def encode_with_sources(document):
        if 'candidates' in document:
            document['candidates'][0]['source_urls'] = source_urls
        return encode(document)

    monkeypatch.setattr(change_feeds, 'canonical_bytes', encode_with_sources)
    outbox, request, ids = _mixed_request(public)
    candidates, _ = publisher.verified_artifacts(outbox, request)
    assert candidates[ids['price_day_pass']]['source_urls'] == source_urls
    assert all(f['publication_state'] == 'unknown' for f in _row(_explain(public))['fields'])
    _deployed_batch(public, outbox, request, ids)
    detail = _explain(public)
    assert detail['counts']['reflected_fields'] == 0
    assert all(f['publication_state'] == 'unknown' for f in _slug(detail)['fields'])


def test_publication_follows_data_root_when_ig_is_separate(public, monkeypatch, tmp_path):
    outbox, request, ids = _mixed_request(public)
    _deployed_batch(public, outbox, request, ids)
    publisher_root = tmp_path / 'publisher'
    monkeypatch.setenv('HANSET_DATA_DIR', str(publisher_root))
    result = _explain(public)
    assert result['counts']['reflected_fields'] == 0
    assert result['inputs']['publication'] == 'unknown'
    publisher_root.mkdir()
    (tmp_path / 'publication').rename(publisher_root / 'publication')
    assert _explain(public)['counts']['reflected_fields'] == 1
    monkeypatch.setattr(gaps, 'DATA', str(publisher_root))
    monkeypatch.delenv('HANSET_DATA_DIR')
    assert _explain(public)['counts']['reflected_fields'] == 1
    monkeypatch.setenv('HANSET_DATA_DIR', 'relative')
    assert _explain(public)['inputs']['publication'] == 'invalid'


@pytest.mark.parametrize('failure', ['missing', 'incompatible', 'snapshot_unavailable', 'missing_entity', 'wrong_type'])
def test_twin_failure_cannot_clear_a_branch_collision(public, failure):
    outbox, request, ids = _mixed_request(public)
    _deployed_batch(public, outbox, request, ids)
    other = _branch(2)
    _map(public, (TARGET, 'sample'), (other, 'fixture'))
    path = public.twin_dir / 'twin.sqlite3'
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO entities VALUES ('shared','branch')")
        db.executemany("INSERT INTO candidate_branches VALUES (?,'shared')",
                       [('active:' + t['venue_key'],) for t in (TARGET, other)])
    assert _row(_explain(public))['primary_result'] == 'duplicate_twin_branch'
    if failure == 'missing':
        path.unlink()
    elif failure == 'incompatible':
        with closing(sqlite3.connect(path)) as db:
            db.execute('DROP TABLE entities')
    elif failure in ('missing_entity', 'wrong_type'):
        with closing(sqlite3.connect(path)) as db, db:
            if failure == 'missing_entity':
                db.execute('DELETE FROM entities')
            else:
                db.execute("UPDATE entities SET entity_type='brand'")
        assert not gaps.report(public, inventory(), TODAY)['summary']['twin_duplicate_venues']
    else:
        path.with_name(path.name + '-wal').touch()
    detail = _explain(public)
    expected = 'incompatible' if failure in ('missing_entity', 'wrong_type') else failure
    assert detail['state'] == 'partial' and detail['inputs']['twin'] == expected
    for row in (_row(detail), _slug(detail)):
        assert row['mapping_state'] == row['primary_result'] == 'unknown'
        assert all(not f['linked'] and f['publication_state'] == 'unknown' for f in row['fields'])
    assert _slug(detail)['twin_duplicate'] is None
    assert not detail['counts']['linked_fields'] and not detail['counts']['reflected_fields']
    assert detail['counts']['current_official_candidates'] == 3


def test_exposed_pending_request_and_failed_or_invalid_generation(public):
    outbox, request, _ = _mixed_request(public)
    detail = _explain(public)
    assert all(f['publication_state'] == 'pending' for f in _row(detail)['fields'])
    assert _slug(detail)['primary_result'] == 'publication_pending'
    _json(outbox.receipts / TODAY.isoformat() / request['request_id'] / 'attempt-failed.json',
          {'schema_version': 1, 'request_id': request['request_id'], 'generation_digest': request['generation_digest'],
           'status': 'failed', 'completed_at': NOW.isoformat(), 'recorded_at': NOW.isoformat(),
           'deployment_attempt_id': 'f' * 32})
    assert _slug(_explain(public))['primary_result'] == 'publication_failed'
    (outbox.generations / request['generation_digest'] / 'manifest.json').write_text('{}')
    detail = _explain(public)
    assert detail['inputs']['publication'] == 'invalid'
    assert all(f['publication_state'] == 'unknown' for f in _row(detail)['fields'])


@pytest.mark.parametrize('damaged', ['baseline_time', 'previous_json', 'previous_detector', 'previous_value',
                                     'missing_qualifier', 'null_qualifier'])
def test_malformed_history_retains_approval_and_public_denominators(public, damaged):
    _stores(public, TARGET)
    with closing(collector(public.data_dir)) as db, db:
        _record(db, detected=True)
        claim, = store.read_claims(db)
        row = {**TARGET, 'url': URL, 'final_url': URL, 'seen_at': NOW.isoformat(),
               'content_hash': claim['content_hash'], 'source_authorization': source_authorization(TARGET, URL)}
        changes.insert_observation(db, row, [claim])
        changes.process_pending(db, [TARGET])
        if damaged == 'baseline_time':
            db.execute("UPDATE web_change_baselines SET observed_at='invalid'")
        elif damaged == 'previous_detector':
            db.execute("UPDATE web_change_observations SET detector_version='old' WHERE observed_seq=1")
        else:
            values = json.loads(db.execute('SELECT values_json FROM web_change_observations WHERE observed_seq=1')
                                .fetchone()[0])
            if damaged == 'missing_qualifier':
                del values[0]['qualifier_key']
            elif damaged == 'null_qualifier':
                values[0]['qualifier_key'] = None
            else:
                values[0]['value_json'] = '999'
            db.execute('UPDATE web_change_observations SET values_json=? WHERE observed_seq=1',
                       ('{' if damaged == 'previous_json' else json.dumps(values),))
    result = _explain(public)
    assert len(result['by_approval']) == 1 and len(result['by_slug']) == 2
    assert _row(result)['fields'][0]['prior_comparison'] == 'unknown'
    assert _row(result)['fields'][0]['observation_state'] == 'unknown'
    if damaged != 'previous_detector':
        assert result['state'] == 'partial' and result['inputs']['baselines'] == 'incompatible'
        assert result['counts']['linked_fields'] == 0


@pytest.mark.parametrize('kind', ['observation', 'receipt'])
def test_unrecognized_url_identity_mode_holds_apparent_success(public, kind):
    outbox, request, ids = _mixed_request(public)
    _deployed_batch(public, outbox, request, ids)
    with closing(collector(public.data_dir)) as db, db:
        if kind == 'observation':
            store.remember_web_target_observation(db, URL, 'empty_body', observed_at=NOW.isoformat(),
                                                  identity_mode='unknown_mode')
        else:
            db.execute("UPDATE receipts SET identity_mode='unknown_mode'")
    detail = _explain(public)
    assert detail['counts']['reflected_fields'] == detail['counts']['linked_fields'] == 0
    assert _row(detail)['primary_result'] == 'unknown'


def test_pending_grant_restoration_and_review_only_backlog(public, monkeypatch):
    monkeypatch.setenv('HANSET_COLLECT_MODEL_ONLY', '')
    _stores(public, TARGET)
    with closing(collector(public.data_dir)) as db:
        _record(db, rules=True)
    detail = _explain(public)
    assert _row(detail)['claims'][0]['model_state'] == 'review_required'
    with closing(collector(public.data_dir)) as db, db:
        db.execute('UPDATE web_receipt_scopes SET binding_current=0')
        db.execute('UPDATE receipts SET binding_current=0')
    detail = _explain(public)
    assert _row(detail)['claims'][0]['model_state'] == 'binding_restore_pending'
    assert detail['rules_backlog'] == {'binding_restore_pending': 1}
    with closing(collector(public.data_dir)) as db, db:
        db.execute("INSERT INTO inventory_retirements SELECT 'default',receipt_id FROM receipts")
    row = _row(_explain(public))
    assert row['stored_binding'] is False and row['assessed_binding'] is True
    assert row['claims'][0]['model_state'] == 'review_required'


@pytest.mark.parametrize('failure', ['missing', 'incompatible', 'snapshot_unavailable'])
def test_runtime_failure_never_restores_a_retired_grant(public, failure):
    _stores(public, TARGET)
    with closing(collector(public.data_dir)) as db, db:
        _record(db)
        db.execute('UPDATE web_receipt_scopes SET binding_current=0')
        db.execute('UPDATE receipts SET binding_current=0')
        db.execute("INSERT INTO inventory_retirements SELECT 'default',receipt_id FROM receipts")
    restored = _explain(public)
    assert _row(restored)['assessed_binding'] is True
    assert not _slug(restored)['stored_coverage']['direct_claims']
    with closing(runtime.connect(public.active_dir)) as db, db:
        db.execute("""INSERT INTO extraction_retries(requested_url,venue_id,venue_key,reason,retry_at,fetch_url,retry_state)
                      VALUES (?,?,?,'source_binding_changed',?,?,'review')""", (URL, *identity(TARGET), NOW.isoformat(), URL))
    held = _explain(public)
    assert _row(held)['assessed_binding'] is False and held['counts']['current_official_candidates'] == 0
    path = public.active_dir / 'collect-runtime.sqlite3'
    if failure == 'missing':
        path.unlink()
    elif failure == 'incompatible':
        with closing(sqlite3.connect(path)) as db:
            db.execute('DROP TABLE extraction_retries')
    else:
        path.with_name(path.name + '-wal').touch()
    detail = _explain(public)
    assert detail['state'] == 'partial' and detail['inputs']['runtime'] == failure
    assert _row(detail)['stored_binding'] is False and _row(detail)['assessed_binding'] is None
    assert detail['counts']['current_official_candidates'] == detail['counts']['linked_fields'] == 0
    assert not detail['approved_evidence'].get('current')


def test_classification_timeout_preserves_independent_receipt_and_candidate(public, monkeypatch):
    _stores(public, PAIR)
    with closing(collector(public.data_dir)) as db:
        _record(db, PAIR, rules=True)
        _record(db, PAIR, OTHER)

    def timeout(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(policy_audit.reconfirm, 'classify', timeout)
    detail = _explain(public)
    assert detail['inputs']['collector'] == 'ok' and detail['inputs']['reconfirmation'] == 'unknown'
    assert _row(detail)['claims'][0]['model_state'] == 'unknown'
    assert _row(detail, OTHER)['direct_claims'] == detail['counts']['linked_fields'] == 1
    (public.active_dir / 'collect-runtime.sqlite3').unlink()
    missing = _explain(public)
    assert missing['inputs']['runtime'] == 'missing' and missing['rules_backlog'] is None
    assert missing['inputs']['collector'] == 'ok' and missing['counts']['matched_receipt_rows'] == 2
    assert missing['counts']['linked_fields'] == 1
    with closing(runtime.connect(public.active_dir)) as db, db:
        db.execute("""INSERT INTO extraction_retries(requested_url,venue_id,venue_key,reason,retry_at,fetch_url)
                      VALUES (?,?,?,'pending_extraction',?,?)""", (URL, *identity(PAIR), b'invalid', URL))
    malformed = _explain(public)
    assert malformed['inputs']['runtime'] == 'invalid'
    assert malformed['inputs']['collector'] == 'ok' and malformed['counts']['linked_fields'] == 1


# --- Six review-fix regression tests (1229a-02) ---

def test_re_extraction_success_uses_refresh_result(public):
    """Fix 1: a later successful re-extraction overrides an empty_extraction receipt."""
    _stores(public, TARGET)
    content = store.digest('1일권 20,000원')
    value = {'ticket': 'day_pass', 'amount': 20000}
    quote = '1일권 20,000원'
    kept, _ = ground.ground(quote, [{'field': 'price_day_pass', 'quote': quote, 'value': value}], web=True)
    assert len(kept) == 1
    auth = source_authorization(TARGET, URL)
    with closing(collector(public.data_dir)) as db:
        store.record(db, kind='web', url=URL, text_hash=content, claims=[], disposition='applied',
                     seen_at=SEEN.isoformat(), venue_id=TARGET['venue_id'], venue_key=TARGET['venue_key'],
                     grant_scope='default', requested_url=URL, final_url=URL, clock=FakeClock(SEEN),
                     hash_version=store.FULL_HASH_VERSION, domains=TARGET['domains'], authorization=auth)
        store.record(db, kind='web', url=URL, text_hash=content, claims=kept, disposition='applied',
                     seen_at=NOW.isoformat(), venue_id=TARGET['venue_id'], venue_key=TARGET['venue_key'],
                     grant_scope='default', requested_url=URL, final_url=URL, clock=FakeClock(NOW),
                     hash_version=store.FULL_HASH_VERSION, domains=TARGET['domains'], authorization=auth,
                     facts_only=True, refresh=True)
    result = _explain(public)
    assert result['approved_evidence']['current'] == 1
    assert result['totals']['current_official'] == 1
    assert result['counts']['linked_fields'] == 1
    row = _row(result)
    assert row['latest_receipt'] == 'applied'
    assert 'empty_extraction' not in row['reasons']


def test_refresh_still_empty_extraction_stays_blocked(public):
    """Fix 1 (negative): a non-applied refresh keeps the empty_extraction blocker."""
    _stores(public, TARGET)
    content = store.digest('1일권 20,000원')
    auth = source_authorization(TARGET, URL)
    with closing(collector(public.data_dir)) as db:
        store.record(db, kind='web', url=URL, text_hash=content, claims=[], disposition='applied',
                     seen_at=SEEN.isoformat(), venue_id=TARGET['venue_id'], venue_key=TARGET['venue_key'],
                     grant_scope='default', requested_url=URL, final_url=URL, clock=FakeClock(SEEN),
                     hash_version=store.FULL_HASH_VERSION, domains=TARGET['domains'], authorization=auth)
        store.record(db, kind='web', url=URL, text_hash=content, claims=[], disposition='applied',
                     seen_at=NOW.isoformat(), venue_id=TARGET['venue_id'], venue_key=TARGET['venue_key'],
                     grant_scope='default', requested_url=URL, final_url=URL, clock=FakeClock(NOW),
                     hash_version=store.FULL_HASH_VERSION, domains=TARGET['domains'], authorization=auth,
                     facts_only=True, refresh=True)
    result = _explain(public)
    row = _row(result)
    assert row['latest_receipt'] == 'empty_extraction'
    assert 'empty_extraction' in row['reasons']
    assert result['counts']['linked_fields'] == 0


def test_ledger_validation_failure_blocks_slot_eligibility(public):
    """Fix 2: a failed ledger validation is a block, not an absent slot."""
    outbox, request, ids = _mixed_request(public)
    _deployed_batch(public, outbox, request, ids)
    (outbox.root / 'ledger.json').write_text('{}')
    detail = _explain(public)
    assert detail['inputs']['publication'] == 'invalid'
    price = next(f for f in _row(detail)['fields'] if f['field'] == 'price_day_pass')
    assert price['displayability'] == 'unknown'
    assert price['publication_state'] == 'unknown'
    assert detail['counts']['linked_fields'] == 0
    assert detail['counts']['reflected_fields'] == 0
    assert 'reflected' not in _row(detail)['reasons']


def test_shared_slot_co_supporting_change_needs_observation_verification(public):
    """Fix 3: each co-supporting change of a shared slot is observation-verified."""
    outbox, request, ids = _mixed_request(public, second_price=True)
    with closing(collector(public.data_dir)) as db, db:
        # Corrupt only the second source's baseline value so its observation
        # can no longer be verified while its receipt/generation still looks
        # deployed. The primary (URL) change stays intact.
        db.execute("UPDATE web_change_baselines SET value_json='garbage' WHERE source_identity=?", (OTHER,))
    _deployed_batch(public, outbox, request, ids)
    detail = _explain(public)
    price = next(f for f in _row(detail)['fields'] if f['public_field'] == 'price')
    assert price['publication_state'] == 'unknown'
    assert detail['counts']['reflected_fields'] == 0
    assert 'reflected' not in _row(detail)['reasons']


def test_expired_closure_uses_closure_is_active(public, monkeypatch):
    """Fix 4: an expired closure is not a displayed closure."""
    site = gaps._builder()
    slug = 'sample'
    closed = {'closed': '매주 월요일 휴무', 'until': '2026-12-01', 'checked': '2026-11-01',
              'url': URL, 'source': 'Official page'}
    monkeypatch.setattr(site, 'CLOSED_ALL', {slug: closed})
    assert site.closure_is_active(closed, TODAY) is False
    assert not site.active_closed(TODAY)
    venues, *_ = site.load(TODAY)
    by_slug = {v['slug']: v for v in venues}
    display = gaps._Display(by_slug, TODAY, gaps._projection(),
                            gaps.ops_health.PublicationProof(site.DATA, site, NOW, {}))
    assert display._state(slug, 'closures', 'Closure', None, None, None) == {'closure': None}
    future = {**closed, 'until': '2027-01-01'}
    monkeypatch.setattr(site, 'CLOSED_ALL', {slug: future})
    assert site.closure_is_active(future, TODAY) is True
    assert display._state(slug, 'closures', 'Closure', None, None, None) == {'closure': future}


def test_retry_snapshot_cuts_only_future_failures(public):
    """Fix 5: future-timestamped retry failures are dropped; past/null are kept."""
    _stores(public, TARGET)
    with closing(runtime.connect(public.active_dir)) as db, db:
        db.execute("""INSERT INTO extraction_retries(requested_url,venue_id,venue_key,reason,retry_at,fetch_url,
                      retry_state,first_failed_at,last_failed_at)
                      VALUES (?,?,?,'pending_extraction',?,?,'pending',?,?)""",
                   (URL, *identity(TARGET), (NOW + timedelta(hours=1)).isoformat(), URL,
                    (NOW - timedelta(minutes=1)).isoformat(), (NOW - timedelta(minutes=1)).isoformat()))
    with policy_audit.retry_snapshot(public, now=NOW) as retries:
        assert list(retries.execute('SELECT * FROM extraction_retries')) != []  # past failure kept
    with closing(runtime.connect(public.active_dir)) as db, db:
        db.execute('UPDATE extraction_retries SET last_failed_at=?',
                   ((NOW + timedelta(minutes=1)).isoformat(),))
    with policy_audit.retry_snapshot(public, now=NOW) as retries:
        assert list(retries.execute('SELECT * FROM extraction_retries')) == []  # future failure dropped


def test_future_rules_claim_is_cut_by_reference_time(public):
    """Fix 5: a claim seen after the reference time is not classified as backlog."""
    _stores(public, TARGET)
    with closing(collector(public.data_dir)) as db:
        _record(db, rules=True, at=NOW + timedelta(minutes=1))
    detail = _explain(public)
    item, = _row(detail)['claims']
    assert item['model_state'] == item['latest_attempt'] == 'unknown'
    assert detail['rules_backlog'] is not None and 'awaiting_model' not in detail['rules_backlog']


def test_duplicate_source_url_survives_active_db_down(public):
    """Fix 6: policy-only blockers survive an unavailable Active DB."""
    _stores(public, TARGET)
    _policy(public, [_approve(TARGET, URL), _approve(TARGET, URL)])
    (public.active_dir / 'active.sqlite3').unlink()
    detail = _explain(public)
    row = _row(detail)
    assert row['audit_reason'] == 'duplicate_source_url'
    assert row['primary_result'] == 'duplicate_source_url'
    assert 'duplicate_source_url' in row['reasons']
    assert detail['counts']['current_official_urls'] is None
    assert detail['state'] == 'partial'
    assert detail['audit']['blocked_reasons'] == {'duplicate_source_url': 2}
