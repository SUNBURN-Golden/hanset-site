"""Offline counterexamples to source re-admission. No live stores or providers."""
from contextlib import closing
from datetime import datetime
import json
import sqlite3
from unittest.mock import Mock

import pytest

from crawler import evidence
from crawler.config import Rejected
from hanset_active.collect import changes, revocations, runtime, service, source_impact, source_metrics, store
from hanset_active.collect.config import CollectSettings, official_site
from hanset_active.collect.handoff import Outbox
from hanset_active.collect.targets import eligible_jobs, resolve_jobs, target_fingerprint
from hanset_active.collect.web_grants import WebGrants, record_receipt_scope
from hanset_active.crawl_policy import LEGACY, COLLECTION, DISCOVERY
from hanset_active.db import connect
from hanset_active.util.documents import classify
from hanset_active.util.source_policy import COLLECT_DENIED, collection_denial
from hanset_active.util.timeutil import FakeClock, KST
from hanset_twin.store import connect as twin_connect
from tests.active_bot.test_collect_changes import FIXTURES, TARGET, URL, observe
from tests.active_bot.test_collect_retry4 import fake_requests, reply
from tests.active_bot.test_collect_subpages import html
from tests.active_bot.test_collect_web import _targets


@pytest.mark.parametrize('policy', (LEGACY, COLLECTION, DISCOVERY))
def test_actual_dispatch_and_redirect(bot, monkeypatch, policy):
    bot.policy = policy
    public = 'https://hycoach.ai.example.test/visit?name=naver.com'
    origin = 'https://origin.test'
    middle = 'https://middle.test'
    calls = fake_requests(monkeypatch, bot.settings.data_dir, lambda url: reply(body=html()) if url == public
                          else reply(302, Location=middle if url == origin else 'https://CluB.HYCOACH.AI./'))
    for root in COLLECT_DENIED:
        for value in (root, 'S.' + root.upper() + '.', 'club。' + root):
            url = 'https://' + value + '/'
            assert not official_site(url)
            assert bot.fetch(url, kind='robots').outcome == 'denied'
            assert not bot.register_candidate(url)
    for bad in ('https://%6eaver.com', 'https://@hycoach.ai', 'https://naver.com:bad',
                'https://venue.test/%2561Thletes%252fprofile', 'https://venue.test/clubs/Tokyo'):
        assert collection_denial(bad)
    assert not calls
    assert bot.fetch(public).ok
    assert bot.fetch(origin).outcome == 'denied'
    assert not bot.fetch(origin).ok
    assert not bot.fetch(middle).ok
    assert not bot.fetch(origin + '/staff/../').ok
    assert not bot.register_candidate(origin)
    assert calls == [public, origin, middle]


@pytest.mark.parametrize('response', [reply(403), reply(body=b'<main>captcha</main>'),
                                      reply(body=b'<main>Sign in<input type="password"></main>')])
def test_refusal_survives_retry(bot, monkeypatch, response):
    url = 'https://spa.test/visit'
    calls = fake_requests(monkeypatch, bot.settings.data_dir, lambda _: response)
    for _ in range(2):
        assert bot.fetch(url).outcome in ('blocked', 'login_wall')
    assert not bot.fetch('https://spa.test/staff/../visit').ok
    assert calls == [url]


def test_primary_entity_precedes_incidental_nodes():
    def verdict(kind, country):
        return classify({'structured': {'jsonld': [{'@graph': [
            {'@type': 'WebPage', 'mainEntity': {'@id': '#main'}},
            {'@id': '#main', '@type': kind, 'address': {'addressCountry': country}},
            {'@type': 'Person'}, {'@type': 'SportsEvent'}]}]}}, URL)
    assert verdict('HealthClub', 'KR')['reason'] is None
    assert verdict('HealthClub', 'JP')['reason'] == 'foreign_document'
    assert verdict('Person', 'KR')['reason'] == 'personal_data'
    assert verdict('SportsEvent', 'US')['reason'] == 'foreign_document'


def test_mixed_review_and_directory_revalidation():
    url = 'https://crossfitlist.com/visit'
    policy = dict(origin='https://crossfitlist.com', paths=['/'], official_venues=['local'], public=True)
    cfg = {'policies': [policy]}
    facts = evidence.observations(cfg, url, 'local', [{'field': 'rates'}], 1, 'r')
    assert (facts[0]['source_type'], facts[0]['rate_kind']) == ('clue', 'clue_rate')
    facts[0].update(source_type='official', locator='main', quote='example')
    record = dict(venue_id='local', extracted_facts=facts, privacy_status='passed')
    with pytest.raises(Rejected):
        evidence.review(record, [facts[0]['evidence_id']], 1, cfg, conflicts=[])
    with pytest.raises(Rejected):
        evidence.observations(cfg, 'https://naver.me', 'local', [], 1, 'r')


def test_revoke_old_success_all_scopes_and_pending(tmp_path, monkeypatch):
    settings = CollectSettings(tmp_path/'ig', tmp_path/'active', tmp_path/'twin')
    connect(settings.active_dir/'active.sqlite3').close()
    with closing(store.connect(settings.data_dir)) as db:
        oid, _ = observe(db, detect=False)
        rid = db.execute('SELECT receipt_id FROM receipts').fetchone()[0]
        with db:
            db.execute("UPDATE receipts SET final_url='https://map.naver.com/visit'")
            record_receipt_scope(db, 'other', rid, None)
            revocations.enforce(db)
        assert not changes.rebaseline_candidates(db, [TARGET])
        changes.bootstrap_baselines(db, [TARGET])
        changes.process_pending(db, [TARGET])
        assert db.execute('SELECT processed FROM web_change_observations WHERE observation_id=?', (oid,)).fetchone()[0] == 2
        assert not db.execute('SELECT 1 FROM web_change_baselines').fetchone()
        with db:
            db.execute('UPDATE receipts SET final_url=requested_url,binding_current=1')
            record_receipt_scope(db, 'new', rid, None)
        assert not db.execute('SELECT 1 FROM web_receipt_scopes WHERE binding_current=1').fetchone()
        assert not changes.rebaseline_candidates(db, [TARGET])
    path = settings.data_dir/'web_targets.json'
    _targets(path, URL, venue_key=TARGET['venue_key'])
    fetch, model, search = Mock(), Mock(), Mock()
    monkeypatch.setattr(service.Fetcher, 'fetch', fetch)
    for _ in range(2):
        service.run_web(settings, clock=FakeClock(), targets_path=path, testing=True, qwen_session=model, search=search)
    assert not fetch.called and not model.post.called and not search.called


@pytest.mark.parametrize('added', [False, True])
def test_transition_only_removes_policy_sources(tmp_path, added):
    url = 'https://sample.test/hours'
    target = dict(TARGET, urls=[url], official_urls=[url], domains={'sample.test'})
    old = dict(target, official_urls=[url, 'https://hycoach.ai/club'], domains={'sample.test','hycoach.ai'})
    with closing(store.connect(tmp_path/'ig')) as db:
        observe(db, target=target)
        before = target_fingerprint(old, historical=True)
        with db:
            db.execute('UPDATE receipts SET authorization_json=replace(authorization_json,?,?)',
                       (target_fingerprint(target), before))
            db.execute('UPDATE web_change_baselines SET target_fingerprint=?', (before,))
            db.execute('UPDATE web_change_observations SET target_fingerprint=?', (before,))
        if added:
            target['official_urls'].append(url + '/new')
        inventory = dict(authorization=[target], previous_authorization=[old], db_status='ok',
                         recorded_venues=[dict(target, state='active', website=url)])
        grants = WebGrants(db, 'default', complete=True, disabled=set(), testing=True)
        jobs, _ = resolve_jobs([target], search=None, db=None, clock=FakeClock(), testing=True)
        eligible, _, _ = eligible_jobs(jobs, grant_scope='default', testing=True)
        for _ in range(2):
            grants.reconcile(eligible, inventory)
        assert db.execute('SELECT count(*) FROM binding_transitions').fetchone()[0] == int(not added)
        assert db.execute('SELECT binding_current FROM receipts').fetchone()[0] == int(not added)
        assert before in db.execute('SELECT authorization_json FROM receipts').fetchone()[0]
        assert db.execute("SELECT target_fingerprint FROM web_change_observations").fetchone()[0] == before
        if not added:
            assert store.read_claims(db)[0]['source_authorization']['target_fingerprint'] == target_fingerprint(target)
            assert db.execute('SELECT target_fingerprint FROM web_change_baselines').fetchone()[0] == target_fingerprint(target)


def test_mixed_request_survives_restart_only_as_clean_generation(tmp_path):
    from hanset_active.collect.change_feeds import export_changes
    settings = CollectSettings(tmp_path/'ig', tmp_path/'active', tmp_path/'twin')
    box = Outbox(tmp_path)
    slot = datetime(2026, 11, 2, 4, 15, tzinfo=KST)
    with closing(store.connect(settings.data_dir)) as db:
        other = dict(TARGET, venue_id='second', venue_key='other', urls=['https://other.test'], domains={'other.test'})
        for day, value in enumerate((FIXTURES['hours']['before'], FIXTURES['hours']['after']), 1):
            for t in (TARGET, other):
                observe(db, value=value, day=day, target=t, detect=False)
            changes.process_pending(db, [TARGET, other])
        req = box.prepare(settings.data_dir, export_changes(db, settings.data_dir), slot)
        assert len(req['change_ids']) == 2
        box.expose(req)
        rid = db.execute('SELECT receipt_id FROM receipts WHERE venue_id=?', (TARGET['venue_id'],)).fetchone()[0]
        with db:
            revocations.revoke_receipt(db, rid, 'foreign_document')
            revocations.retire_changes(db)
        assert not Outbox(tmp_path).current(req)
        with pytest.raises(ValueError, match='publication_revoked'):
            box.expose(req)
        clean = box.prepare(settings.data_dir, export_changes(db, settings.data_dir), slot)
        assert clean['request_id'] != req['request_id'] and len(clean['change_ids']) == 1
        assert box.current(clean)
        assert db.execute('SELECT count(*) FROM web_change_events').fetchone()[0] == 2


def test_impact_no_identifiers_and_no_missing_as_zero(tmp_path):
    cfg = CollectSettings(tmp_path/'ig', tmp_path/'active', tmp_path/'twin')
    assert source_impact.report(cfg)['state'] == 'incomplete' and not list(tmp_path.iterdir())
    with closing(connect(cfg.active_dir/'active.sqlite3')) as db, db:
        for key, kind, parent, field in (('one', 'directory', 'two', 'url'), ('two', 'search', 'one', 'parent_url')):
            db.execute('INSERT INTO tasks(task_id,dedupe_key,kind,parent_task_id,payload) VALUES (?,?,?,?,?)',
                       (key, key, kind, parent, json.dumps({field: 'https://hycoach.ai/private-path'})))
        db.execute("""INSERT INTO tasks(task_id,dedupe_key,kind,payload) VALUES
                   ('unrelated','x','directory','{"note":"hycoach.ai"}')""")
    store.connect(cfg.data_dir).close()
    runtime.connect(cfg.active_dir).close()
    twin_connect(cfg.twin_dir/'twin.sqlite3').close()
    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob('*')}
    report = source_impact.report(cfg)
    assert report['state'] == 'ok' and report['unique']['tasks'] == 2
    assert report['historical'] == {'observations': 75, 'crawl_tasks': 851}
    assert not any(v in json.dumps(report) for v in ('hycoach.ai', 'private-path', 'unrelated'))
    assert before == {p: p.stat().st_mtime_ns for p in tmp_path.rglob('*')}
    clock = FakeClock()
    for _ in range(2):
        def cycle():
            source_metrics.count('http', URL)
            source_metrics.count('controls')
            return True
        source_metrics.cycle(cfg, 'daily_collect', clock, cycle)
        clock.sleep(86400)
    assert [row['normal'] for row in source_impact.report(cfg)['cycles']] == [True, True]



def test_mixed_batch_and_reconfirmation_do_not_send_denied_fragments():
    from hanset_active.collect import reconfirm
    from hanset_active.collect.web_extraction import answer_batch
    router = Mock()
    router.ask.return_value = [([], [])]
    denied = {'_source': 'https://club.hycoach.ai/visit', 'text': 'excluded fixture'}
    allowed = {'_source': URL, 'text': 'control fixture'}
    assert list(answer_batch(router, [])) == []
    first, second, third = answer_batch(router, [denied, allowed, dict(allowed, _parent=denied['_source'])])
    assert first[-1] == third[-1] == 'source_unavailable' and second[-1] is None
    assert router.ask.call_args.args[0] == [{'index': 0, 'text': allowed['text']}]
    answers = {}
    reconfirm.dispatch(router, 'offline', {(URL, 'x', 0): denied}, answers)
    assert router.ask.call_count == 1 and answers == {}


def test_manual_denial_before_search_and_transport(tmp_path, monkeypatch):
    settings = CollectSettings(tmp_path/'ig', tmp_path/'active', tmp_path/'twin')
    connect(settings.active_dir/'active.sqlite3').close()
    path = settings.data_dir/'web_targets.json'
    settings.data_dir.mkdir()
    path.write_text(json.dumps({'schema_version': 1, 'targets': [
        {'name': 'Sample', 'venue_key': 'sample', 'venue_id': 'sample',
         'official_urls': ['https://CLUB.HYCOACH.AI./gym'],
         'tavily': {'venue_id': 'sample', 'field': 'hours'}}]}))
    fetch, model, search = Mock(), Mock(), Mock()
    monkeypatch.setattr(service.Fetcher, 'fetch', fetch)
    for override in (path, None):
        result = service.run_web(settings, clock=FakeClock(), targets_path=override, testing=True,
                                 qwen_session=model, search=search)
        assert result['reason'] == 'no_targets'
    assert not fetch.called and not model.post.called and not search.called


def test_legacy_terminal_observation_cannot_seed(tmp_path):
    with closing(store.connect(tmp_path/'ig')) as db:
        observe(db, detect=False)
        with db:
            db.execute('DELETE FROM web_change_evidence')
            db.execute('UPDATE web_change_observations SET processed=2')
        changes.bootstrap_baselines(db, [TARGET])
        assert not changes.rebaseline_candidates(db, [TARGET])
        assert not db.execute('SELECT 1 FROM web_change_baselines').fetchone()


def test_foreign_primary_stops_after_response(bot, monkeypatch):
    page = b'<main><h1>Sample Spa</h1><script type="application/ld+json">{"@type":"HealthClub","address":{"addressCountry":"JP"}}</script></main>'
    calls = fake_requests(monkeypatch, bot.settings.data_dir, lambda _: reply(body=page))
    assert bot.fetch(URL).outcome == 'denied'
    assert not bot.fetch(URL).ok
    assert calls == [URL]



def test_denied_destination_retires_earlier_success_and_dependent_scope(tmp_path):
    with closing(store.connect(tmp_path/'ig')) as db:
        observe(db)
        first = db.execute('SELECT receipt_id FROM receipts').fetchone()[0]
        other = dict(TARGET, urls=[URL + '/child'])
        observe(db, target=other, detect=False)
        child = db.execute('SELECT receipt_id FROM receipts WHERE receipt_id!=?', (first,)).fetchone()[0]
        with db:
            assert record_receipt_scope(db, 'child', child, URL)
            revocations.revoke_target(db, URL, 'foreign_document')
            assert not record_receipt_scope(db, 'new', child, URL)
            assert not record_receipt_scope(db, 'new', first, None)
            revocations.retire_changes(db)
        assert not revocations.live_claim(db, db.execute('SELECT claim_id FROM claims WHERE receipt_id=?',
                                                         (first,)).fetchone()[0])
        # Independent evidence for the child survives in its own default scope.
        assert [tuple(r) for r in db.execute('SELECT scope,receipt_id FROM web_receipt_scopes WHERE binding_current=1')] == [
            ('default', child)]
        assert not db.execute("SELECT 1 FROM web_change_baselines WHERE state='active'").fetchone()


def test_shared_chain_redirect_cannot_transfer_ownership():
    from hanset_active.collect.targets import restrict_targets, source_authorization
    first = dict(TARGET, urls=[URL])
    second = dict(TARGET, venue_id='second', venue_key='south', urls=[URL + '/south'])
    target, _ = restrict_targets([first, second])
    assert source_authorization(target, URL, URL)
    assert not source_authorization(target, URL, second['urls'][0])
    assert not source_authorization(target, URL, URL + '/unresolved')
    assert not source_authorization(restrict_targets([first], complete=False)[0], URL, URL)


def test_preflight_keeps_historical_rows_out_of_dispatch(tmp_path):
    settings = CollectSettings(tmp_path/'ig', tmp_path/'active', tmp_path/'twin')
    bad = 'https://hycoach.ai'
    seeds = tmp_path/'seeds.json'
    seeds.write_text(json.dumps({'seeds': [bad, URL]}))
    linux = tmp_path/'registry.json'
    linux.write_text(json.dumps({'policies': [dict(origin=bad, public=True, paths=['/'])], 'seeds': [bad]}))
    check, other = source_impact.inputs(settings, (), linux=linux, seeds=seeds)
    assert check['invalid'] == 0 and check['retired'] == 2
    assert other['retained'] == other['retired'] == 1
    from crawler.config import load
    with pytest.raises(Rejected):
        load(linux)


def test_graph_relative_and_absolute_identifiers_and_incidental_about():
    graph = [{'@type': 'WebPage', 'mainEntity': {'@id': '#root'}, 'about': {'@id': '#related'}},
             {'@id': '#related', '@type': 'Person'},
             {'@id': URL + '#root', '@type': 'schema:HealthClub', 'address': {'@id': '#address'}},
             {'@id': '#address', 'addressCountry': 'KR'}]
    assert classify({'structured': {'jsonld': graph}}, URL)['reason'] is None
    graph[-1]['addressCountry'] = 'TW'
    assert classify({'structured': {'jsonld': graph}}, URL)['reason'] == 'foreign_document'


def test_adhoc_success_cannot_substitute_for_default_even_with_explicit_approval(tmp_path):
    from hanset_active.collect.promotion import assess
    from tests.active_bot.test_collect_promotion import approval

    with closing(store.connect(tmp_path/'ig')) as db:
        observe(db)
        with db:
            db.execute("UPDATE web_receipt_scopes SET scope='temporary'")
        a = approval(URL, venue_id=TARGET['venue_id'], venue_key=TARGET['venue_key'])
        assert assess(store.read_claims(db), [], {'approvals': [a], 'fingerprint': 'f' * 64},
                      now=FakeClock().now(), review_authorization=[dict(TARGET, official_urls=[URL])])['facts'] == []
        assert not changes.rebaseline_candidates(db, [TARGET])


def test_recovery_does_not_reopen_expired_denied_work(tmp_path):
    from hanset_active.runner import recover

    with closing(connect(tmp_path/'active.sqlite3')) as db, db:
        for key, url in [('clean', URL), ('bad', 'https://cdninstagram.com/asset')]:
            db.execute("""INSERT INTO tasks(task_id,dedupe_key,kind,state,url) VALUES (?,?,'fetch','running',?)""",
                       (key, key, url))
            db.execute("""INSERT INTO failures(failure_id,task_id,state,next_at,url)
                       VALUES (?,?,'failed','2000-01-01',NULL)""", (key, key))
        recover(db, clock=FakeClock())
        for table in ('tasks', 'failures'):
            assert dict(db.execute(f'SELECT task_id,state FROM {table}')) == {'bad': 'dead', 'clean': 'pending'}


@pytest.mark.parametrize('wall', ['captcha', 'Sign in<input type="password">', 'Subscription required'])
def test_rendered_refusal_shared_after_restart(bot, monkeypatch, wall):
    from hanset_active.extract import browser
    from hanset_active.fetcher import Fetcher
    from tests.active_bot.test_extractors import browser_request, install_fake_browser, SHELL

    calls = fake_requests(monkeypatch, bot.settings.data_dir, lambda _: reply(body=SHELL.encode()))
    install_fake_browser(monkeypatch, [browser_request(URL, navigation=True)], '<main>' + wall + '</main>')
    result = browser.fetch(bot, URL)
    assert result.outcome in ('blocked', 'login_wall') and not result.content
    with closing(Fetcher(bot.settings, bot.db, bot.clock, policy=COLLECTION)) as other:
        assert browser.fetch(other, URL).outcome == 'blocked'
        assert not other.fetch(URL).ok
    assert calls == [URL]


@pytest.mark.parametrize('blocked', [True, False])
def test_redirect_scope_and_policy_have_different_effects(bot, monkeypatch, blocked):
    destination = 'https://m.naver.me/visit' if blocked else 'https://unrelated.example/visit'
    calls = fake_requests(monkeypatch, bot.settings.data_dir, lambda _: reply(302, Location=destination))
    directory = bot.settings.data_dir.parent / 'ig'
    with closing(store.connect(directory)) as db:
        observe(db)
        parent = db.execute('SELECT receipt_id FROM receipts').fetchone()[0]
        observe(db, target=dict(TARGET, urls=[URL + '/child']), detect=False)
        child = db.execute('SELECT receipt_id FROM receipts WHERE receipt_id!=?', (parent,)).fetchone()[0]
        with db:
            # Recreate a legacy child whose only approval came via this parent.
            db.execute('DELETE FROM web_grant_parents WHERE receipt_id=?', (child,))
            db.execute('DELETE FROM web_receipt_scopes WHERE receipt_id=?', (child,))
            assert record_receipt_scope(db, 'temporary', parent, None)
            for scope in ('default', 'temporary'):
                assert record_receipt_scope(db, scope, child, URL)
    result = bot.fetch(URL, url_allowed=lambda url: url == URL)
    assert result.denial_code == ('denied_host' if blocked else 'outside_scope')
    assert result.denied_hop == 1 and result.url == URL and destination not in repr(result)
    for _ in range(2):
        with closing(store.connect(directory)) as db, db:
            db.audit_dir = bot.settings.data_dir
            revocations.enforce(db)
            assert db.execute('SELECT sum(binding_current) FROM receipts').fetchone()[0] == (0 if blocked else 2)
            assert db.execute('SELECT sum(binding_current) FROM web_receipt_scopes').fetchone()[0] == (0 if blocked else 4)
            if blocked:
                assert not record_receipt_scope(db, 'temporary', child, URL)
    assert not bot.fetch(URL, url_allowed=lambda url: url == URL).ok
    assert calls == [URL] * (1 if blocked else 2)


@pytest.mark.parametrize('case', ['normal', 'missing', 'duplicate', 'interrupted', 'no_control', 'no_http',
                                  'partial', 'unknown', 'version', 'untracked_attempt', 'missing_consumption'])
def test_consecutive_slots_fail_closed(tmp_path, case):
    settings = CollectSettings(tmp_path/'ig', tmp_path/'active', tmp_path/'twin')
    clock = FakeClock()
    def run():
        if case != 'no_http':
            source_metrics.count('http', URL)
        if case != 'no_control':
            source_metrics.count('controls')
        if case in ('partial', 'unknown'):
            source_metrics.count('incomplete' if case == 'partial' else 'unresolved')
        if case == 'untracked_attempt':
            source_metrics.count('model_attempts')
        if case == 'missing_consumption':
            source_metrics.count('publication')
        return case != 'interrupted'
    source_metrics.cycle(settings, 'wide_collect', clock, run)
    if case == 'version':
        path, = (settings.active_dir / 'source-cycles').glob('*.json')
        path.write_text(json.dumps(dict(json.loads(path.read_text()), policy_version='previous')))
    clock.sleep(14400 if case == 'missing' else 7200)
    source_metrics.cycle(settings, 'wide_collect', clock, run)
    if case == 'duplicate':
        source_metrics.cycle(settings, 'wide_collect', clock, run)
    result = source_metrics.recent(settings.active_dir)
    assert len(result) == 2 and all(r['two_consecutive'] == (case == 'normal') for r in result)


def test_mixed_seed_sources_keep_independent_grant(bot):
    from collections import defaultdict
    from hanset_active.discover.candidates import Candidates, Observation, promoted_rows
    from hanset_active.collect.targets import derive_promoted_targets
    records = Candidates(bot.db, bot.clock, profile=bot.settings.profile, testing=True)
    for key in ('first', 'second'):
        url = URL + '/' + key
        with bot.db:
            records.record(Observation('Example Sauna', 'sauna', 'sitemaps', url,
                                       fetch_url=url, ownership='verified', record_key=key, single_venue=True))
    with bot.db:
        bot.db.execute("UPDATE seed_candidates SET source_url='https://hycoach.ai',status='promoted'")
        bot.db.execute("UPDATE seed_candidate_sources SET source_url='https://hycoach.ai' WHERE record_key='first'")
    rows = promoted_rows(bot.db)
    assert len({r['id'] for r in rows}) == 1 and len({r['evidence_url'] for r in rows}) == 2
    result, = derive_promoted_targets(rows, recorded_official_urls=defaultdict(set), testing=True)
    assert result['urls'] == result['official_urls'] == [URL + '/second']


@pytest.mark.parametrize('variant', ['empty', 'invalid', 'same', 'other'])
def test_temporary_runs_leave_default_pending_and_baseline_untouched(tmp_path, monkeypatch, variant):
    from tests.active_bot.test_collect_subpages import fake_pages
    from tests.active_bot.test_collect_unchanged import Model, enable_qwen
    cfg = CollectSettings(tmp_path/'ig', tmp_path/'active', tmp_path/'twin')
    connect(cfg.active_dir / 'active.sqlite3').close()
    with closing(store.connect(cfg.data_dir)) as db:
        observe(db)
        observe(db, value=FIXTURES['hours']['after'], day=2, detect=False)
        def snapshot():
            return [[tuple(row) for row in db.execute('SELECT * FROM ' + table)] for table in
                    ('web_change_baselines', 'web_change_observations', 'web_change_events', 'publication_evidence')]
        before = snapshot()
        assert before[0] and len(before[1]) == 2
        path = tmp_path/'temporary.json'
        entry = dict(enabled=True, venue_id='other' if variant == 'other' else TARGET['venue_id'],
                     venue_key=TARGET['venue_key'], name=TARGET['name'], official_urls=[URL])
        path.write_text('{' if variant == 'invalid' else json.dumps(
            dict(schema_version=1, targets=[] if variant == 'empty' else [entry])))
        enable_qwen(monkeypatch)
        calls = fake_pages(monkeypatch, {URL: html()})
        result = service.run_web(cfg, targets_path=path, testing=True, qwen_session=Model(), clock=FakeClock())
        if variant in ('same', 'other'):
            assert calls == [URL]
        else:
            assert result['reason'] == ('targets_invalid' if variant == 'invalid' else 'no_targets')
        assert before == snapshot()


def test_daily_plan_limit_does_not_truncate_execution_or_revoke_receipts(tmp_path, monkeypatch):
    from tests.active_bot.test_collect_web import _fake_workset, enable_qwen, WebModel, _hours_answer
    enable_qwen(monkeypatch)
    settings, path, urls, _, fetched = _fake_workset(tmp_path, monkeypatch, 103, source=lambda _: "운영시간 06:00-22:00. " + "Visitor information. " * 8)
    clock = FakeClock()
    model = WebModel(lambda items, _: _hours_answer(items, used=400))
    def run():
        return service.run_web(settings, clock=clock, testing=True, qwen_session=model)['success']
    assert source_metrics.cycle(settings, 'daily_collect', clock, run)
    plan = json.loads(next((path.parent / 'plans').glob('????-??-??.json')).read_text())
    assert len(plan['web_targets']) == 100 and set(fetched) == set(urls)
    assert run() and len(fetched) == 103
    with closing(store.connect(settings.data_dir)) as db:
        assert db.execute("SELECT count(*) FROM web_receipt_scopes WHERE scope='default' AND binding_current=1").fetchone()[0] == 103
        assert db.execute('SELECT count(*) FROM web_change_observations WHERE processed=1').fetchone()[0] == 103
    cycle, = source_metrics.recent(settings.active_dir)
    assert cycle['counts']['total_model_inputs'] == 103
    assert cycle['counts']['total_model_attempts'] == len(model.calls)
    assert cycle['complete'] and not cycle['normal']  # injected fetcher never reached HTTP




def test_audit_copies_only_default_retry_with_its_parent(tmp_path):
    from hanset_active.collect.policy_audit import _retry_snapshot
    cfg = CollectSettings(tmp_path/'ig', tmp_path/'active', tmp_path/'twin')
    with closing(runtime.connect(cfg.active_dir)) as db, db:
        for scope in ('default', 'temporary'):
            db.execute("""INSERT INTO extraction_retries
                (requested_url, venue_id, venue_key, reason, retry_at, fetch_url, scope, parent_url)
                VALUES (?, 'sample', 'sample', 'retry', 'later', ?, ?, ?)""",
                (URL, URL, scope, URL + '/' + scope))
    with closing(runtime.connect(tmp_path/'copy')) as snapshot:
        _retry_snapshot(cfg, snapshot)
        assert snapshot.execute('SELECT scope,parent_url FROM extraction_retries').fetchall() == [
            ('default', URL + '/default')]


def test_temporary_success_cannot_put_default_in_binding_review(tmp_path, monkeypatch):
    from tests.active_bot.test_collect_subpages import ROOT, setup_run, fake_pages
    from tests.active_bot.test_collect_unchanged import Model, TEXT, enable_qwen
    enable_qwen(monkeypatch)
    urls = [ROOT, ROOT + '/about']
    settings, path = setup_run(tmp_path, monkeypatch, urls)
    temporary = tmp_path/'temporary.json'
    data = json.loads(path.read_text())
    data['targets'][0]['official_urls'] = [ROOT]
    temporary.write_text(json.dumps(data))
    calls = fake_pages(monkeypatch, {url: html(text=TEXT) for url in urls})
    for override in (temporary, None):
        result = service.run_web(settings, targets_path=override, testing=True, clock=FakeClock(), qwen_session=Model())
        assert result['success'] and not result['counts'].get('binding_review'), result['reason']
    assert calls.count(ROOT) == 2
    with closing(store.connect(settings.data_dir)) as db:
        assert db.execute("SELECT count(*) FROM receipts WHERE storage_scope='default'").fetchone()[0] == 2
        assert not db.execute('PRAGMA foreign_key_check').fetchall()


def test_primary_club_country_survives_offer():
    club = {'@type': 'HealthClub', 'addressCountry': 'JP', 'mainEntity': {'@type': 'Offer'}}
    verdict = classify({'structured': {'jsonld': [club]}}, URL)
    assert verdict['country_status'] == 'foreign' and verdict['reason'] == 'foreign_document'


def test_mixed_offline_review_aliases(tmp_path):
    from hanset_active.collect.ground import offline_diagnostics
    from hanset_active.collect.plan import load_targets
    from hanset_active.collect.targets import canonical_requested_url

    path = tmp_path / 'targets.json'
    aliases = [URL, URL + '#hours']
    _targets(path, URL, official_urls=aliases + ['https://hycoach.ai/'])
    with offline_diagnostics():
        (target,), status = load_targets(path)
        assert status == 'ok'
        assert target['review_inputs'] == {canonical_requested_url(URL): {('Silver Sauna', u) for u in aliases}}


def test_promoted_property_requires_matching_evidence():
    from collections import defaultdict
    from hanset_active.collect.targets import derive_promoted_targets, source_authorization

    registered = 'https://chain.example/clubs/seoul'
    def row(key, path, address):
        url = 'https://chain.example/clubs/' + path
        return dict(matched_kind='venue', matched_id='local', venue_key='local', venue_state='active',
                    name='Example Gym', venue_city='서울', venue_website=registered, official=1,
                    evidence_url=url, fetch_url=url, record_key=key, revision='one', ownership_evidence='verified',
                    fields_json=json.dumps(dict(name='Example Gym', address=address)))

    records = [row('local', 'seoul/hours', 'Seoul, Korea'), row('foreign', 'fukuoka', 'Fukuoka, Japan'),
               row('unknown', 'elsewhere', ''), row('conflict', 'seoul/visit', 'Fukuoka, Japan'),
               row('other', 'seoul/contact', 'Busan, Korea'),
               dict(row('origin', 'seoul/prices', '서울'), evidence_url='https://chain.example/clubs/elsewhere')]
    recorded = defaultdict(set)
    target, = derive_promoted_targets(records, recorded_official_urls=recorded)
    assert source_authorization(target, records[0]['fetch_url'])
    assert all(not source_authorization(target, r['fetch_url']) for r in records[1:])
    assert target['urls'] == [registered + '/hours']
    assert recorded['local', 'local'] == set(target['urls'])
