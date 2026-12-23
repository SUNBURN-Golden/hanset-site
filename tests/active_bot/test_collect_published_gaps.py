"""De-identified public, target and collector fixtures. No network, model or deployment."""
from contextlib import closing
from datetime import date, timedelta
import json
import os
import sqlite3

import pytest

from hanset_active.collect import published_gaps as gaps, target_inventory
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
