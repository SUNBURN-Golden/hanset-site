"""Offline proof of the two paths from one grounded, synthetic observation.

Promotion produces internal facts. Only the independent change detector and
review outbox feed PublicationInputs. Never run a deployment command here.
"""
from contextlib import closing
from datetime import datetime, timedelta
import json
import sys

import pytest

from hanset_active.collect import change_feeds, changes, store
from hanset_active.collect.config import CollectSettings
from hanset_active.collect.diagnostic_db import ledger
from hanset_active.collect.ground import ground
from hanset_active.collect.handoff import Outbox
from hanset_active.collect.official_review import direct_evidence
from hanset_active.collect.service import run_promote
from hanset_active.collect.targets import source_authorization
from hanset_active.util.timeutil import FakeClock, KST
from scripts import auto_publish as publisher
from tests.active_bot.test_collect_promotion import approval, policy
import build_site as builder

DAY = datetime(2026, 12, 19, 4, 15, tzinfo=KST)
URL = 'https://sample.test/fees'
TARGET = {'venue_id': 'sample', 'venue_key': 'sample', 'name': 'Sample Spa',
          'urls': [URL], 'official_urls': [URL], 'domains': {'sample.test'}}


def _claim(db, url=URL, amount=20000):
    text = f'1일권 {amount:,}원'
    proposed = {'field': 'price_day_pass', 'quote': text, 'value': {'amount': amount, 'ticket': 'day_pass'}}
    kept, dropped = ground(text, [proposed], web=True)
    assert kept and not dropped
    auth = source_authorization(TARGET, url)
    _, ids = store.record(db, kind='web', url=url, text_hash=store.digest(text), disposition='applied',
                          claims=kept, venue_id='sample', venue_key='sample', seen_at=DAY.isoformat(),
                          requested_url=url, final_url=url, authorization=auth, domains=TARGET['domains'],
                          hash_version=store.FULL_HASH_VERSION, grant_scope='default', clock=FakeClock(DAY))
    claim, = [r for r in store.read_claims(db) if r['claim_id'] in ids]
    row = {**TARGET, 'url': url, 'final_url': url, 'content_hash': store.digest(text),
           'seen_at': DAY.isoformat(), 'source_authorization': auth}
    return row, claim


def _stage(stage, monkeypatch):
    site = stage / 'site'
    content = site / 'content'
    content.mkdir(parents=True)
    (site / 'static').symlink_to(builder.ROOT / 'static', target_is_directory=True)
    (content / 'pages').symlink_to(builder.ROOT / 'content/pages', target_is_directory=True)
    for key, value in {'DATA': stage, 'ROOT': site, 'VERIFIED': stage / 'data/verified',
                       'ARTICLES': [], 'FOREIGNER': {}, 'CLOSED_ALL': {}, 'CLOSED_MONTH': {}}.items():
        monkeypatch.setattr(builder, key, value)
    for name in ('ads', 'closed_days', 'events', 'events_en'):
        (content / (name + '.json')).write_text('{}')
    venue = {'slug': 'sample', 'title': 'Sample Spa', 'csv': 'saunas', 'kind': '호텔 사우나',
             'location': 'Seoul', 'summary': 'Synthetic example', 'status': 'verified'}
    (content / 'venues.json').write_text(json.dumps(
        {'Sample Spa': {**venue, 'facts': [['요금', '{price}']]}}))
    (content / 'venues_en.json').write_text(json.dumps(
        {'sample': {**venue, 'facts': [['Price', '{price}']]}}))
    (stage / 'boxes.csv').write_text('name,website,drop_in_price_krw\n')
    (stage / 'events.csv').write_text('name\n')
    (stage / 'saunas.csv').write_text(
        'name,confidence,price_krw,source_url,website,city,last_verified\n'
        'Sample Spa,high official,15000,https://sample.test,https://sample.test,Seoul,2026-12-01\n')


def test_grounded_official_transition_through_outbox_to_release(tmp_path, monkeypatch, capsys):
    settings = CollectSettings(data_dir=tmp_path/'ig', active_dir=tmp_path/'active', twin_dir=tmp_path/'twin')
    from hanset_active.db import connect as active_connect
    active_connect(settings.active_dir / 'active.sqlite3').close()
    stage = tmp_path / 'stage'
    _stage(stage, monkeypatch)
    settings.data_dir.mkdir()
    (settings.data_dir/'web_targets.json').write_text(json.dumps({'schema_version': 1, 'targets': [
        {k: TARGET[k] for k in ('venue_id', 'venue_key', 'name', 'official_urls')}]}))
    (settings.data_dir/'site_slug_map.json').write_text(json.dumps(
        {'sample': {'venue_key': 'sample', 'site_slug': 'sample'}}))
    outbox = Outbox(tmp_path)
    with closing(store.connect(settings.data_dir)) as db:
        # A baseline is not itself a publication event.
        publisher.synthetic_observation(db, TARGET, DAY - timedelta(days=1),
                                        {'ticket': 'day_pass', 'scope': 'unspecified', 'amount': 15000})
        assert change_feeds.export_changes(db, settings.data_dir)['reason'] == 'no_events'
        row, claim = _claim(db)
        # The predecessor is historical evidence, not a simultaneous current price.
        with db:
            db.execute('''INSERT INTO claim_reconciliations(claim_id, disposition, at, source_receipt_id, extractor)
                SELECT claim_id, 'superseded', ?, receipt_id, 'model' FROM claims WHERE claim_id!=?''',
                       (DAY.isoformat(), claim['claim_id']))
    assert direct_evidence(claim, DAY)
    assert not direct_evidence(claim, DAY + timedelta(days=91))
    path = policy(settings, approval(URL))
    review = run_promote(settings, policy_path=path, clock=FakeClock(DAY))
    fact, = review['facts']
    assert fact['qualification_basis'] == 'official' and fact['normalized_value'] == 20000
    assert fact['supporting_claim_ids'] == [claim['claim_id']]
    assert review['auto_publish_to_site'] is False and not outbox.requests.exists()

    with closing(store.connect(settings.data_dir)) as db:
        assert changes.insert_observation(db, row, [claim])
        assert changes.process_pending(db, [TARGET])['processed'] == 1
        result = change_feeds.export_changes(db, settings.data_dir)
        request = outbox.prepare(settings.data_dir, result, DAY, job='daily_collect')
        assert request and len(request['change_ids']) == 1
        outbox.expose(request)
        assert changes.insert_observation(db, row, [claim])
        assert changes.process_pending(db, [TARGET])['processed'] == 0
        assert change_feeds.export_changes(db, settings.data_dir) == result
        outbox.expose(request)
        assert len(list(outbox.requests.glob('*.json'))) == 1
    candidates, proposals = publisher.verified_artifacts(outbox, request)
    mapping = publisher.validate_mapping(settings.data_dir)
    with ledger(settings.data_dir / 'collector.sqlite3') as source:
        inputs = publisher.PublicationInputs(stage)
        declined = [{'venue_id': 'sample', 'venue_key': 'sample', 'decision': 'declined',
                     'names': [], 'aliases': [], 'slugs': ['sample'], 'official_urls': [URL]}]
        with pytest.raises(publisher.rm.GateError):
            inputs.project(source, candidates, proposals, mapping, [], declined, DAY.date())
        allowed = [{'venue_id': 'sample', 'venue_key': 'sample', 'slugs': ['sample'],
                    'names': ['Sample Spa'], 'aliases': [], 'official_urls': [URL],
                    'decision': 'allowed', 'decided_on': '2026-12-01'}]
        slots, _, applied, _, notes = inputs.project(source, candidates, proposals, mapping, [], allowed, DAY.date(), DAY)
        assert applied == set(request['change_ids']) and not notes
        assert 'saunas.csv' in inputs.materialize()
        replay = publisher.PublicationInputs(stage)
        assert replay.project(source, candidates, proposals, mapping, slots, allowed, DAY.date(), DAY)[0] == slots
        assert replay.materialize() == {}

    dist = tmp_path / 'release'
    monkeypatch.setattr(sys, 'argv', ['build_site.py', '--release', '--out', str(dist)])
    builder.main(release_date=DAY.date().isoformat())
    assert 'leak check OK' in capsys.readouterr().out
    detail = (dist / 'finder/sample/index.html').read_text()
    assert '₩20,000' in detail and '₩15,000' not in detail
    assert f'Checked 2026.12.19 · <a href="{URL}"' in detail
    assert '₩29,000' not in detail and 'blog.example.test' not in detail

    revoked = run_promote(settings, policy_path=policy(settings), clock=FakeClock(DAY))
    assert not revoked['facts'] and revoked['fact_candidates'][0]['review_state'] == 'evidence_hold'
    with closing(store.connect(settings.data_dir)) as db:
        changes.process_pending(db, [])  # The web authorization is independently withdrawn.
        allowed = [{'venue_id': 'sample', 'venue_key': 'sample', 'slugs': ['sample'],
                    'names': ['Sample Spa'], 'aliases': [], 'official_urls': [URL],
                    'decision': 'allowed', 'decided_on': '2026-12-01'}]
        assert not publisher.PublicationInputs(stage).project(
            db, candidates, proposals, mapping, [], allowed, DAY.date(), DAY)[2]


@pytest.mark.parametrize('url', [
    'https://blog.example.test/post', 'https://airbnb.com/rooms/sample',
    'https://sample.test/other-branch', 'https://elsewhere.test/fees',
])
def test_unapproved_sources_cannot_generate_a_release_transition(tmp_path, url):
    settings = CollectSettings(data_dir=tmp_path/'ig', active_dir=tmp_path/'active', twin_dir=tmp_path/'twin')
    with closing(store.connect(settings.data_dir)) as db:
        row, claim = _claim(db, url, 29000)
        assert not direct_evidence(claim, DAY)
        assert changes.insert_observation(db, row, [claim]) is None
        assert change_feeds.export_changes(db, settings.data_dir)['reason'] == 'no_events'
    report = run_promote(settings, policy_path=policy(settings, approval(URL)), clock=FakeClock(DAY))
    assert report['state'] == 'ok' and not report['facts']


def test_conflicting_prices_on_one_page_are_held(tmp_path):
    settings = CollectSettings(data_dir=tmp_path/'ig', active_dir=tmp_path/'active', twin_dir=tmp_path/'twin')
    with closing(store.connect(settings.data_dir)) as db:
        publisher.synthetic_observation(db, TARGET, DAY - timedelta(days=1),
                                        {'ticket': 'day_pass', 'scope': 'unspecified', 'amount': 15000})
        text = '1일권 20,000원 / 1일권 28,000원'
        claims = [ground(f'1일권 {n:,}원', [dict(field='price_day_pass', quote=f'1일권 {n:,}원',
                          value=dict(amount=n, ticket='day_pass'))], web=True)[0][0] for n in (20000, 28000)]
        auth = source_authorization(TARGET, URL)
        _, ids = store.record(db, kind='web', url=URL, text_hash=store.digest(text), disposition='applied',
                              claims=claims, venue_id='sample', venue_key='sample', seen_at=DAY.isoformat(),
                              final_url=URL, authorization=auth, domains=TARGET['domains'],
                              hash_version=store.FULL_HASH_VERSION, grant_scope='default')
        row = dict(TARGET, url=URL, final_url=URL, content_hash=store.digest(text),
                   seen_at=DAY.isoformat(), source_authorization=auth)
        changes.insert_observation(db, row, [c for c in store.read_claims(db) if c['claim_id'] in ids])
        changes.process_pending(db, [TARGET])
        assert set(changes.review_holds(db).values()) == {'within_observation_conflict'}
        assert not db.execute("SELECT 1 FROM web_change_events WHERE review_reason IS NULL").fetchone()
    review = run_promote(settings, policy_path=policy(settings, approval(URL)), clock=FakeClock(DAY))
    assert review['state'] == 'ok' and review['conflicts'] and not review['facts']
