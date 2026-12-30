"""Offline producer, identity, transport and web-handoff regression coverage."""
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import datetime
import json
import multiprocessing
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from hanset_active import cli, web_proxy
from hanset_active.collect import service, targets
from hanset_active.collect.plan import assemble_targets, run_plan
from hanset_active.collect.store import connect as claim_connect
from hanset_active.config import Settings
from hanset_active.crawl_policy import COLLECTION, DISCOVERY, is_korean_news
from hanset_active.db import connect
from hanset_active.discover import datago, seeds
from hanset_active.discover.candidates import Candidates, Observation, promoted_rows
from hanset_active.discover.search import Hit, SearchProvider, Tavily
from hanset_active.fetcher import Fetcher, USER_AGENT
from hanset_active.locks import RunLock
from hanset_active.search import budget, tavily
from hanset_active.util.timeutil import FakeClock
from hanset_active.venues import seed
from tests.active_bot.test_collect_deepseek import HOURS, enable_qwen
from tests.active_bot.test_collect_plan import env
from tests.active_bot.test_collect_unchanged import Model
from tests.active_bot.test_tavily import Response

_BATHS = datago.HOST + '/public_baths/info'
_GYMS = datago.HOST + '/fitness_centers/info'
_TEST_CREDENTIAL = 'fixture-license-marker'
_PRIVATE_FIELD = 'fixture-private-field'
_ADDRESS = '서울특별시 강남구 예시로 10-12'
_OWN = 'https://seedspa.test/sauna'
_BLOG = 'https://blog.naver.com/seed-spa-a'
_OTA = 'https://booking.com/seed-spa-a'


@pytest.fixture
def state(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / 'active', testing=True, min_interval=0, global_gap=0)
    clock = FakeClock()
    monkeypatch.setenv('HANSET_DATAGO_KEY_FILE', str(tmp_path / 'license-key'))
    with closing(connect(settings.data_dir / 'active.sqlite3')) as db:
        yield settings, clock, db


def response(status=200, body=b'', content_type='text/html', **headers):
    if isinstance(body, str):
        body = body.encode()
    if isinstance(body, dict):
        body = json.dumps(body, ensure_ascii=False).encode()
        content_type = 'application/json'
    return SimpleNamespace(status_code=status, headers={'Content-Type': content_type, **headers},
                           iter_content=lambda size: iter([body]), close=lambda: None)


def transport(monkeypatch, routes):
    calls = []

    def get(session, url, **kwargs):
        assert session.headers['User-Agent'] == USER_AGENT
        assert not session.trust_env and kwargs['allow_redirects'] is False
        calls.append(url)
        return routes(url) if callable(routes) else routes.get(url, response(404))

    monkeypatch.setattr(requests.Session, 'get', get)
    return calls


def license_key(tmp_path, mode=0o600):
    path = tmp_path / 'license-key'
    path.write_text(_TEST_CREDENTIAL)
    path.chmod(mode)


def license_row(index=1, name='Seed Spa A', status='01', **fields):
    return {'MNG_NO': f'row-{index}', 'BPLC_NM': name, 'ROAD_NM_ADDR': _ADDRESS,
            'SALS_STTS_CD': status, 'DAT_UPDT_PNT': '2026-01-01 12:01:00',
            'LCPMT_YMD': '20260101', 'TELNO': _PRIVATE_FIELD,
            'OWNER_NAME': _PRIVATE_FIELD, 'MEMO': _TEST_CREDENTIAL,
            'CRD_INFO_X': '12345.125', 'CRD_INFO_Y': '54321.125', **fields}


def license_page(page, total, rows):
    return response(body={'response': {'header': {'resultCode': '00'}, 'body': {
        'pageNo': page, 'totalCount': total, 'items': rows}}})


def invoke(state, sources, **kwargs):
    settings, clock, db = state
    return seeds.discover(settings, db, sources=sources, clock=clock, **kwargs)


def candidate_state(db):
    return [(table, [tuple(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY 1')])
            for table in ('seed_candidates', 'seed_candidate_sources', 'seed_venues')]


@pytest.mark.parametrize('mode,status', [(None, 'skipped:no_key'), (0o644, 'skipped:unsafe_key')])
def test_cli_skips_license_credentials_without_dispatch(state, tmp_path, monkeypatch, capsys, mode, status):
    settings, _, _ = state
    if mode is not None:
        license_key(tmp_path, mode)
    calls = transport(monkeypatch, {})
    assert cli.main(['--data-dir', str(settings.data_dir), 'seeds', 'discover', '--source', 'datago']) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and json.loads(lines[0])['sources']['licenses']['status'] == status
    assert calls == []


def test_license_resume_inclusive_replay_and_privacy(state, tmp_path, monkeypatch, capsys):
    settings, clock, db = state
    license_key(tmp_path)
    frozen_id = seed(db, [{'name': 'Box B', 'website': 'https://other.example.test/'}], clock=clock)
    fail = True
    first_page = [license_row()] + [license_row(i, 'Closed Spa', '03') for i in range(2, 101)]

    def routes(url):
        query = parse_qs(urlsplit(url).query)
        assert query['serviceKey'] == [_TEST_CREDENTIAL] and query['returnType'] == ['json']
        assert query['numOfRows'] == ['100'] and query['cond[SALS_STTS_CD::EQ]'] == ['01']
        page = int(query['pageNo'][0])
        if url.startswith(_GYMS):
            return license_page(1, 2, [license_row(1, 'CrossFit Box B'), license_row(2, 'Off Topic')])
        if 'cond[DAT_UPDT_PNT::GTE]' in query:
            assert query['cond[DAT_UPDT_PNT::GTE]'] == ['2026-01-01 12:01:00']
            return license_page(1, 2, [license_row(), license_row(101, 'Seed Spa C', ROAD_NM_ADDR='서울 강남구 예시로 20')])
        if page == 1:
            return license_page(1, 101, first_page)
        if fail:
            return response(503)
        return license_page(2, 101, [license_row(101, 'Seed Spa C', ROAD_NM_ADDR='서울 강남구 예시로 20')])

    calls = transport(monkeypatch, routes)
    first = invoke(state, ['licenses'])
    assert first['new'] == 1 and first['sources']['licenses']['status'] == 'partial:license_request'
    fail = False
    start = len(calls)
    second = invoke(state, ['licenses'])
    assert second['new'] == 2 and parse_qs(urlsplit(calls[start]).query)['pageNo'] == ['2']
    before = candidate_state(db)
    clock.sleep(7200)
    replay = invoke(state, ['licenses'])
    assert all(replay[key] == 0 for key in seeds.TRANSITIONS)
    assert candidate_state(db) == before
    assert {row[0] for row in db.execute('SELECT name FROM seed_candidates')} == {'Seed Spa A', 'Seed Spa C', 'CrossFit Box B'}
    assert db.execute("SELECT cursor FROM run_checkpoints WHERE checkpoint_id='seed_freeze'").fetchone()[0] == frozen_id
    fields = json.loads(db.execute('SELECT fields_json FROM seed_candidate_sources LIMIT 1').fetchone()[0])
    assert fields['coordinates']['crs'] == 'EPSG:5174' and fields['license_date'] == '2026-01-01'
    assert not db.execute('SELECT 1 FROM budgets_daily').fetchone()
    captured = capsys.readouterr()
    for path in settings.data_dir.glob('active.sqlite3*'):
        payload = path.read_bytes()
        for private in (_TEST_CREDENTIAL, _PRIVATE_FIELD, 'TELNO', 'OWNER_NAME', 'serviceKey'):
            assert private.encode() not in payload
            assert private not in captured.out + captured.err


def test_discovery_goes_past_legacy_aux_limit_and_auth_redirect_stops(state, tmp_path, monkeypatch):
    license_key(tmp_path)
    settings, clock, db = state

    def routes(url):
        page = int(parse_qs(urlsplit(url).query)['pageNo'][0])
        if url.startswith(_GYMS):
            return response(302, Location='https://unsafe.example.test')
        # Real-sized pages exercise the upper bound without retaining raw input.
        rows = [license_row(page * 100 + i, 'Closed Spa', '03') for i in range(100)]
        return license_page(page, 80100, rows)

    calls = transport(monkeypatch, routes)
    result = invoke(state, ['licenses'])
    assert len(calls) == 802 and result['sources']['licenses']['status'] == 'partial:license_request'
    assert db.execute('SELECT count(*) FROM request_log').fetchone()[0] == 802
    assert not db.execute('SELECT 1 FROM budgets_daily').fetchone()
    assert db.execute('SELECT reason FROM failures').fetchone()[0] == 'error'
    assert not any('unsafe.example.test' in call for call in calls)
    legacy = Fetcher(replace(settings, aux_cap=0), db, clock)
    try:
        assert legacy.fetch('https://legacy.example.test/', kind='api').outcome == 'cap_reached'
        assert len(calls) == 802
    finally:
        legacy.close()


def page(name, address='', *, raw='', kind='DaySpa'):
    data = {'@type': kind, 'name': name, 'address': address}
    return response(body=f'<title>{name}</title><main><h1>{name}</h1>{raw}{HOURS}'
                         f'<script type="application/ld+json">{json.dumps(data, ensure_ascii=False)}</script></main>')


@pytest.mark.parametrize('address', [_ADDRESS, ''])
def test_license_and_known_sitemap_attach_to_one_identity(state, tmp_path, monkeypatch, address):
    settings, clock, db = state
    license_key(tmp_path)
    approved = tmp_path / 'origins.json'
    approved.write_text(json.dumps(['https://seedspa.test/']))
    seed(db, approved_sources=approved, clock=clock)
    index = '<sitemapindex><sitemap><loc>https://seedspa.test/areas.xml</loc></sitemap></sitemapindex>'
    sitemap_body = f'<urlset><url><loc>{_OWN}</loc></url></urlset>'

    def routes(url):
        if url.startswith(_BATHS):
            return license_page(1, 1, [license_row()])
        if url.startswith(_GYMS):
            return license_page(1, 0, [])
        return {'https://seedspa.test/robots.txt': response(body='User-agent: *\nDisallow: /', content_type='text/plain'),
                'https://seedspa.test/sitemap.xml': response(body=index, content_type='application/xml'),
                'https://seedspa.test/areas.xml': response(body=sitemap_body, content_type='application/xml'),
                _OWN: page('Seed Spa A', address)}.get(url, response(404))

    calls = transport(monkeypatch, routes)
    result = invoke(state, ['licenses', 'sitemaps'])
    assert result['new'] == result['resolved'] == result['promoted'] == result['duplicate'] == 1
    row, = db.execute('SELECT * FROM seed_candidates')
    assert row['name'] == 'Seed Spa A' and row['official_domain'] == 'seedspa.test'
    assert {tuple(row) for row in db.execute('SELECT source_kind, fetch_url FROM seed_candidate_sources')} == {
        ('licenses', None), ('sitemaps', _OWN)}
    before = candidate_state(db)
    first_fetches = sum(call.startswith(_OWN) for call in calls)
    assert first_fetches >= 1
    clock.sleep(7200)
    replay = invoke(state, ['licenses', 'sitemaps'])
    assert all(replay[key] == 0 for key in seeds.TRANSITIONS) and candidate_state(db) == before
    # A page fetched OK within the last week is not re-fetched by the next known-site pass.
    assert sum(call.startswith(_OWN) for call in calls) == first_fetches


def test_alias_hotel_branches_http_only_and_listicle(state):
    settings, clock, db = state
    store = Candidates(db, clock, profile=settings.profile)
    records = [
        Observation('Seed Spa A', 'spa', 'licenses', _BATHS, _ADDRESS),
        Observation('Seed Spa A', 'spa', 'sitemaps', _OWN, fetch_url=_OWN, ownership='venue_page_on_known_site', single_venue=True),
        Observation('Seed Spa Alias', 'spa', 'sitemaps', 'https://seedspa.test/wellness',
                    fetch_url='https://seedspa.test/wellness', ownership='first_party_business', single_venue=True),
        Observation('Hotel Spa Branch', 'hotel_spa', 'sitemaps', 'https://hotel.example/one',
                    '서울 예시로 2', fetch_url='https://hotel.example/one', ownership='venue_name_and_address'),
        Observation('Hotel Spa Branch', 'hotel_spa', 'sitemaps', 'https://hotel.example/two',
                    '서울 예시로 3', fetch_url='https://hotel.example/two', ownership='venue_name_and_address'),
        Observation('Box B', 'gym', 'directories', 'http://box.example.test', fetch_url='http://box.example.test'),
        Observation('Top 5 Spa', 'spa', 'tavily', 'https://blog.test/', fetch_url='https://blog.test/'),
    ]
    counts = Counter()
    with db:
        for item in records:
            counts.update(store.record(item))
    assert counts == {'new': 4, 'duplicate': 2, 'resolved': 3, 'promoted': 3, 'rejected': 1}
    rows = list(db.execute('SELECT name, status, reject_reason FROM seed_candidates'))
    assert [tuple(r) for r in rows].count(('Hotel Spa Branch', 'promoted', None)) == 2
    assert ('Box B', 'new', None) in map(tuple, rows)
    assert ('Top 5 Spa', 'rejected', 'article_title') in map(tuple, rows)
    assert db.execute("SELECT count(*) FROM seed_candidate_sources WHERE fetch_url LIKE 'http:%'").fetchone()[0] == 0


def test_tavily_resolves_public_sources_and_respects_quota(state, monkeypatch):
    settings, clock, db = state
    monkeypatch.setenv('TAVILY_API_KEY', 'fixture-tavily-marker')
    store = Candidates(db, clock, profile=settings.profile)
    with db:
        store.record(Observation('Seed Spa A', 'spa', 'licenses', _BATHS))
    results = [{'url': _BLOG}, {'url': _OTA}, {'url': 'https://runport.example.test/'}]
    calls = transport(monkeypatch, {_BLOG: page('Seed Spa A'), _OTA: page('Seed Spa A'),
                                    'https://runport.example.test/': page('RUNPORT Box B', '서울', kind='ExerciseGym')})
    queries = []

    def post(url, **kwargs):
        assert url == tavily.ENDPOINT and kwargs['headers']['User-Agent'] == USER_AGENT
        queries.append(kwargs['json']['query'])
        return Response({'results': results, 'usage': {'credits': 1}})

    first = invoke(state, ['tavily'], max_calls=1, tavily_transport=post)
    assert first['promoted'] == 1 and first['sources']['tavily']['calls'] == 1
    assert set(calls) == {_OTA, 'https://runport.example.test/'}
    assert db.execute('SELECT official_domain FROM seed_candidates').fetchone()[0] is None
    assert {tuple(r) for r in db.execute('SELECT label_status,verification FROM seed_candidate_sources')} == {('source_claim', '미확인')}
    assert 'Seed Spa A' in queries[0]
    # The one-call rotation next enters nationwide discovery.
    second = invoke(state, ['tavily'], max_calls=1, tavily_transport=post)
    assert second['sources']['tavily']['calls'] == 1 and '서울' in queries[1]
    assert db.execute("SELECT official_domain FROM seed_candidates WHERE name='RUNPORT Box B'").fetchone()[0] == 'example.test'
    assert budget.availability(clock=clock).snapshot.reported_credits == 2

    quota_calls = []

    def quota(url, **kwargs):
        quota_calls.append(kwargs['json']['query'])
        return Response(status=432)

    with db:
        store.record(Observation('Box B', 'crossfit_box', 'licenses', _GYMS))
    result = invoke(state, ['tavily', 'licenses'], tavily_transport=quota)
    assert result['sources']['licenses']['status'] == 'skipped:no_key'
    assert result['sources']['tavily']['status'] == 'tavily_provider_quota' and len(quota_calls) == 1
    assert db.execute("SELECT count(*) FROM request_log WHERE outcome='tavily_provider_quota'").fetchone()[0] == 1
    assert budget.availability(clock=clock).snapshot.used == 3
    assert invoke(state, ['tavily'], max_calls=0, tavily_transport=quota)['sources']['tavily']['calls'] == 0


def test_scheduled_seed_entry_persists_only_in_scope_results(state, tmp_path, monkeypatch):
    from hanset_active.collect.config import CollectSettings
    from hanset_active.collect.scheduled import Scheduled, stamp
    from hanset_active.collect.schedules import JOBS

    settings, clock, db = state
    clock.start = datetime.fromisoformat('2026-11-20T11:16:00+09:00')
    collector = CollectSettings(tmp_path / 'ig', settings.data_dir, tmp_path / 'twin')
    monkeypatch.setenv('HANSET_IG_DIR', str(collector.data_dir))
    monkeypatch.setenv('TAVILY_API_KEY', 'fixture-tavily-marker')
    monkeypatch.setattr(seeds, '_REGIONS', ('서울',))
    monkeypatch.setattr(seeds, '_TOPICS', ('사우나',))
    outside = 'https://other-spa.test/sauna'
    blocked = 'https://blocked-spa.test/sauna'
    calls = transport(monkeypatch, {_OWN: page('Seed Spa A', _ADDRESS),
                                    outside: page('Other Spa', 'Paris'), blocked: response(403)})

    def post(_session, url, **kwargs):
        assert url == tavily.ENDPOINT and kwargs['headers']['User-Agent'] == USER_AGENT
        return Response({'results': [{'url': result} for result in (_OWN, outside, blocked)]})

    monkeypatch.setattr(requests.Session, 'post', post)
    scheduled = Scheduled(tmp_path, collector, clock, testing=True)

    def start(name, slot, fds):
        assert stamp(scheduled.stamps / 'seed_discovery.attempt') == slot
        return SimpleNamespace(wait=lambda: int(not scheduled.payload(name, slot, fds)))

    monkeypatch.setattr(scheduled, 'start_payload', start)
    assert not scheduled.outbox.ready()
    assert scheduled.run_job('seed_discovery') == (0, 'complete')
    assert stamp(scheduled.stamps / 'seed_discovery.attempt') == JOBS['seed_discovery'].latest(clock.now())
    assert [len(rows) for _, rows in candidate_state(db)][:2] == [1, 1]
    assert all(calls.count(url) == 1 for url in (_OWN, outside, blocked))
    clock.sleep(7200)
    assert scheduled.run_job('seed_discovery') == (0, 'complete')
    assert [len(rows) for _, rows in candidate_state(db)][:2] == [1, 1]
    assert calls.count(blocked) == 1


def test_seed_api_is_durably_counted_at_dispatch_before_cutoff(state, monkeypatch):
    _, clock, db = state
    clock.start = datetime.fromisoformat('2026-11-20T23:29:59+09:00')
    monkeypatch.setenv('TAVILY_API_KEY', 'fixture-tavily-marker')

    def post(url, **kwargs):
        row = db.execute("SELECT ts,outcome FROM request_log WHERE adapter='seeds:tavily'").fetchone()
        assert tuple(row) == ('2026-11-20T23:29:59+09:00', None)
        clock.sleep(2)
        return Response({'results': []})

    invoke(state, ['tavily'], max_calls=1, tavily_transport=post)
    row = db.execute("SELECT ts,outcome FROM request_log WHERE adapter='seeds:tavily'").fetchone()
    assert tuple(row) == ('2026-11-20T23:29:59+09:00', 'ok')


def test_public_search_policy_excludes_naver_keeps_runport(state, monkeypatch):
    _, clock, db = state
    monkeypatch.setenv('TAVILY_API_KEY', 'fixture-tavily-marker')
    posts = []

    def post(url, **kwargs):
        posts.append(url)
        return Response({'results': [{'url': _BLOG}, {'url': 'https://runport.example.test/'},
                                     {'url': 'https://instagram.com/venue/'}]})

    provider = Tavily(None, db, clock=clock, public_source=True, transport=post)
    assert {hit.url.rstrip('/') for hit in provider.search('런포트 사우나')} == {'https://runport.example.test'}
    assert Tavily(None, db, clock=clock, transport=post).search('런포트 사우나') == []
    assert len(posts) == 1

    class Generic(SearchProvider):
        endpoint = 'https://search.example.test/'
        name = 'fixture'

        def parse(self, result, limit):
            return [Hit(_BLOG), Hit('https://runport.example.test'), Hit('https://127.0.0.1')]

    generic = Generic(lambda *_, **__: SimpleNamespace(ok=True), db, clock=clock, public_source=True)
    assert len(generic.search('런포트 사우나')) == 1


def test_news_only_robots_spacing_terminal_block_and_direct_fallback(state, monkeypatch):
    settings, clock, db = state
    assert not is_korean_news(_BLOG) and is_korean_news('https://n.news.naver.com/item')
    blog = 'https://blog.example.test/seed-spa-a'
    news = 'https://www.yna.co.kr'
    events = []

    def routes(url):
        events.append((url, clock.monotonic()))
        if url.endswith('/robots.txt'):
            return response(body='User-agent: *\nDisallow: /private\nCrawl-delay: 2.5', content_type='text/plain')
        if url.endswith('/blocked'):
            return response(403)
        return page('Seed Spa A')

    calls = transport(monkeypatch, routes)
    fetcher = Fetcher(settings, db, clock, public_scope=True, policy=DISCOVERY)
    try:
        assert fetcher.fetch(blog).ok
        assert fetcher.fetch(blog + '/other').ok
        assert fetcher.fetch(news + '/page').ok
        assert fetcher.fetch(news + '/page2').ok
        assert fetcher.fetch(news + '/private').outcome == 'robots_disallowed'
        assert fetcher.fetch(blog + '/after-news').ok
        assert fetcher.fetch('https://instagram.com/venue').outcome == 'denied'
        assert fetcher.fetch('https://block.example/blocked').outcome == 'blocked'
        assert fetcher.fetch('https://block.example/blocked').reason == 'resource_hold'
        assert fetcher.fetch('https://block.example/later').ok
        assert events[:2] == [(blog, 0), (blog + '/other', 0)]
        assert events[2:5] == [(news + '/robots.txt', 0), (news + '/page', 5), (news + '/page2', 10)]
        assert news + '/private' not in calls and 'https://block.example/later' in calls
    finally:
        fetcher.close()

    monkeypatch.setattr(web_proxy, 'reachable', lambda proxy: False)
    seen = []

    def get(session, url, **kwargs):
        seen.append(bool(session.proxies))
        if session.proxies:
            raise requests.ConnectionError('fixture')
        return page('Seed Spa A')

    monkeypatch.setattr(requests.Session, 'get', get)
    fetcher = Fetcher(settings, db, clock, proxy='socks5h://127.0.0.1:1080', public_scope=True, policy=DISCOVERY)
    try:
        assert fetcher.fetch('https://outage.example.test/sauna').ok and seen == [True, False]
    finally:
        fetcher.close()


def test_overlapping_discovery_and_collector_locks_are_independent(state):
    settings, clock, db = state
    with RunLock(db, settings.data_dir, 'discovery', clock=clock, filename='seeds-discover.lock', lease_key='seed_discovery'):
        with RunLock(db, settings.data_dir, 'collector', clock=clock):
            assert invoke(state, ['licenses'])['state'] == 'already_running'
            assert {tuple(r) for r in db.execute('SELECT lease_key,run_id FROM run_lease')} == {
                ('collector', 'collector'), ('seed_discovery', 'discovery')}


def _process_fetch(directory, entered, release, events, worker):
    settings = Settings(data_dir=Path(directory), testing=True, min_interval=0, global_gap=0)
    with closing(connect(settings.data_dir / 'active.sqlite3')) as db:
        fetcher = Fetcher(settings, db, FakeClock(), public_scope=True, policy=COLLECTION)

        def get(url, **_):
            events.put((worker, 'start', url))
            if worker == 'first' and url.endswith('/robots.txt'):
                entered.set()
                if not release.wait(10):
                    raise RuntimeError('fixture_timeout')
            events.put((worker, 'end', url))
            if url.endswith('/entry'):
                return response(302, Location='/sauna')
            if url.endswith('/robots.txt'):
                return response(body='User-agent: *\nAllow: /', content_type='text/plain')
            return page('Seed Spa A', raw='Hours and details for visitors. ' * 5)

        fetcher.session.get = get
        try:
            assert fetcher.fetch('https://www.yna.co.kr/' + ('entry' if worker == 'first' else 'other')).ok
        finally:
            fetcher.close()


def test_cross_process_domain_flock_serializes_robots_and_redirects(state):
    settings, _, _ = state
    ctx = multiprocessing.get_context('fork')
    entered, release, events = ctx.Event(), ctx.Event(), ctx.Queue()
    first = ctx.Process(target=_process_fetch, args=(settings.data_dir, entered, release, events, 'first'))
    second = ctx.Process(target=_process_fetch, args=(settings.data_dir, entered, release, events, 'second'))
    first.start()
    try:
        assert entered.wait(5)
        second.start()
        assert events.get(timeout=5)[1] == 'start'
        from queue import Empty
        with pytest.raises(Empty):
            events.get(timeout=0.15)
        release.set()
        first.join(5)
        second.join(5)
        assert first.exitcode == second.exitcode == 0
        assert [events.get(timeout=3)[1] for _ in range(7)] == ['end', 'start', 'end', 'start', 'end', 'start', 'end']
    finally:
        release.set()
        for process in (first, second):
            if process.pid is not None:
                if process.is_alive():
                    process.terminate()
                process.join()
        events.close()


def test_web_collect_consumes_post_freeze_backlog_and_rotates(env, monkeypatch):
    settings, clock, db = env
    enable_qwen(monkeypatch)
    active = Settings(data_dir=settings.active_dir, testing=True, min_interval=0, global_gap=0)
    assert run_plan(settings, clock=clock, testing=True, ranking='local')['state'] == 'done'
    plan_path = next((settings.data_dir / 'plans').glob('*.json'))
    frozen = plan_path.read_bytes()
    store = Candidates(db, clock, profile=active.profile)
    with db:
        for index in range(105):
            url = f'https://seed-{index}.example.test/sauna'
            store.record(Observation(f'Seed Spa {index}', 'spa', 'tavily', url, fetch_url=url))
    assembled = assemble_targets(settings, now=clock.now(), testing=True)
    assert len(assembled['targets']) == 100
    assert len(assembled['authorization']) == len(service._change_targets(settings, testing=True, clock=clock)) == 105
    fixed = {targets.target_fingerprint(row) for row in assembled['authorization']}
    planned_urls = {url for row in assembled['targets'] for url in row['urls']}
    calls = transport(monkeypatch, lambda url: page('Seed Spa B', raw=' Details for visitors. ' * 10))
    result = service.run_web(settings, clock=clock, qwen_session=Model(), testing=True)
    assert result['success'] and len(calls) == 105
    assert plan_path.read_bytes() == frozen
    assert len(set(calls)) == 105 and set(calls) - planned_urls
    clock.sleep(86400)
    model = Model()
    resumed = service.run_web(settings, clock=clock, qwen_session=model, testing=True)
    assert resumed['counts']['unchanged'] == 105 and not model.calls
    after = service._change_targets(settings, testing=True, clock=clock)
    assert {targets.target_fingerprint(row) for row in after} == fixed
    with closing(claim_connect(settings.data_dir)) as receipts:
        assert {tuple(r) for r in receipts.execute('SELECT DISTINCT source_type,status,rights FROM claims')} == {
            ('third_party', 'source_claim', 'internal_review_only')}


def test_public_directories_fetch_korean_detail_and_verify_labelled_homepage(state, monkeypatch):
    _, _, db = state
    crossfit = 'https://www.crossfit.com'
    hyrox = 'https://hyrox.com'
    detail = crossfit + '/affiliate/box-b'
    foreign = crossfit + '/affiliate/box-c'
    owned = 'https://boxb.test/'
    race = hyrox + '/event/fixture-seoul'
    routes = {
        crossfit + '/map': response(body=f'<main><a href="{detail}">CrossFit Box B</a>'
                                        f'<a href="{foreign}">CrossFit Box C</a></main>'),
        detail: response(body='<main><h1>CrossFit Box B</h1><address>Seoul</address>'
                              f'<p>Website <a href="{owned}">Box B</a></p></main>'),
        foreign: page('CrossFit Box C', 'Berlin', kind='ExerciseGym'),
        owned: page('CrossFit Box B', 'Seoul', kind='ExerciseGym'),
        hyrox + '/find-my-race/': response(body=f'<main><a href="{race}">Seoul</a></main>'),
        race: page('HYROX Seoul Event', 'Seoul', kind='SportsEvent'),
    }
    calls = transport(monkeypatch, routes)
    result = invoke(state, ['directories'])
    assert result['promoted'] == 2 and owned in calls and foreign in calls
    candidates = list(db.execute('SELECT name,category,official_domain FROM seed_candidates ORDER BY name'))
    assert list(map(tuple, candidates)) == [('CrossFit Box B', 'crossfit_box', 'boxb.test'),
                                          ('HYROX Seoul Event', 'wellness_event', None)]
    assert {tuple(row) for row in db.execute('SELECT fetch_url,official FROM seed_candidate_sources')} == {
        (detail, 0), (owned, 1), (race, 0)}


_RACES = 'https://hyrox.com/find-my-race/'
_SEOUL_RACE = 'https://hyrox.com/event/fixture-seoul'
_LONDON_RACE = 'https://hyrox.com/event/fixture-london'
_INCHEON_RACE = 'https://hyrox.com/event/hyrox-incheon'
_RENAMED_RACE = 'https://hyrox.com/event/renamed-seoul'


def structured_page(markup, *documents):
    return response(body=markup + ''.join(
        f'<script type="application/ld+json">{json.dumps(document, ensure_ascii=False)}</script>'
        for document in documents))


def assert_no_seed_rows(db):
    assert not db.execute('SELECT 1 FROM seed_candidates').fetchone()
    assert not db.execute('SELECT 1 FROM seed_candidate_sources').fetchone()


@pytest.mark.parametrize('association', ['related', 'unresolved', 'definition_list'])
def test_hyrox_events_london_slug_cannot_use_page_location(state, monkeypatch, association):
    related = {'@type': 'SportsEvent', 'name': 'Fixture Incheon', 'url': _INCHEON_RACE, 'location': 'Incheon'}
    markup = '<h1>Fixture London</h1><dl><dt>Address</dt><dd><a href="/cities">Seoul</a></dd></dl>'
    detail = {
        'related': structured_page('<h1>Fixture London</h1>', {
            '@graph': [{'@type': 'WebPage', '@id': _LONDON_RACE},
                       {'@type': 'WebPage', '@id': _INCHEON_RACE, 'about': related}]}),
        'unresolved': structured_page('<h1>Fixture London</h1>', {
            '@type': 'WebPage', 'mainEntity': '#missing', 'about': related}),
        'definition_list': response(body=markup),
    }[association]
    calls = transport(monkeypatch, {
        _RACES: response(body=f'<a href="{_LONDON_RACE}">Fixture Seoul</a>'),
        _LONDON_RACE: detail,
    })
    assert invoke(state, ['directories'])['promoted'] == 0
    assert _RACES in calls and _LONDON_RACE not in calls
    assert_no_seed_rows(state[2])


@pytest.mark.parametrize('race, detail', [
    (_SEOUL_RACE, structured_page('<h1>Fixture Seoul</h1>', {
        '@type': 'SportsEvent', 'location': {'@type': 'Place', 'name': 'Rome'}})),
    (_SEOUL_RACE, response(body='<h1>Fixture Seoul</h1><span itemprop="location">Singapore</span>')),
    ('https://hyrox.com/ko-kr/event/fixture-seoul',
     response(body='<h1>Fixture Seoul</h1><meta itemprop="addressCountry" content="SG">')),
    ('https://hyrox.com/ko-kr/event/fixture-seoul',
     response(body='<h1>Fixture Seoul</h1><data itemprop="addressCountry" value="SG">KR</data>')),
    ('https://hyrox.com/ko-kr/event/fixture-seoul', structured_page('<h1>Fixture Seoul</h1>',
        {'@id': '#event', '@type': 'SportsEvent', 'name': 'Fixture Seoul'},
        {'@id': '#event', 'location': {'address': {'addressCountry': 'SG'}}})),
    (_SEOUL_RACE, structured_page('<h1>Fixture Seoul</h1>', {'@graph': [
        {'@type': 'Event', 'location': 'Seoul'},
        {'@type': ['SportsEvent'], 'location': [{'@id': '#place'}]},
        {'@id': '#place', 'name': 'Seoul', 'address': {'@id': '#postal'}},
        {'@id': '#postal', 'addressLocality': 'Singapore', 'addressCountry': 'KR'},
    ]})),
    (_SEOUL_RACE, structured_page('<h1>Fixture Seoul</h1>', {
        '@type': 'SportsEvent', 'location': {'@id': '#missing'}, 'addressCountry': 'KR'})),
    (_SEOUL_RACE, response(body='<h1>Fixture Seoul</h1><div itemprop="location">Singapore'
                               '<div itemprop="address"><span itemprop="addressLocality">Seoul</span>'
                               '<meta itemprop="addressCountry" content="KR"></div></div>')),
], ids=['rome-place', 'singapore-text', 'localized-country', 'localized-data-country', 'split-event-country',
        'referenced-address', 'unresolved-place', 'conflicting-microdata'])
def test_hyrox_events_structured_locations_veto_korean_slug(state, monkeypatch, race, detail):
    calls = transport(monkeypatch, {_RACES: response(body=f'<a href="{race}">Race</a>'), race: detail})
    assert invoke(state, ['directories'])['promoted'] == 0
    assert race in calls
    assert_no_seed_rows(state[2])


def test_hyrox_events_article_heading_creates_no_candidate(state, monkeypatch):
    calls = transport(monkeypatch, {
        _RACES: response(body=f'<a href="{_SEOUL_RACE}">Race</a>'),
        _SEOUL_RACE: structured_page('<h1>HYROX Seoul race recap</h1>', {'@type': 'NewsArticle'}),
    })
    assert invoke(state, ['directories'])['promoted'] == 0
    assert _SEOUL_RACE in calls
    assert_no_seed_rows(state[2])


@pytest.mark.parametrize('about_form', ['inline', 'string-ref', 'object-ref'])
def test_hyrox_events_related_event_on_other_page_does_not_name_detail(
        state, monkeypatch, about_form):
    _, _, db = state
    related = {'@type': 'SportsEvent', 'name': 'Fixture Incheon', 'location': 'Incheon'}
    extra = []
    if about_form == 'inline':
        about = related
    else:
        related['@id'] = '#related'
        about = '#related' if about_form == 'string-ref' else {'@id': '#related'}
        extra.append(related)
    detail = structured_page('<h1>HYROX Seoul</h1>', {'@graph': [
        {'@type': 'WebPage', '@id': _SEOUL_RACE},
        {'@type': 'WebPage', '@id': _INCHEON_RACE, 'about': about},
        *extra,
    ]})
    calls = transport(monkeypatch, {
        _RACES: response(body=f'<a href="{_SEOUL_RACE}">Race</a>'),
        _SEOUL_RACE: detail,
    })
    assert invoke(state, ['directories'])['promoted'] == 1
    assert calls.count(_SEOUL_RACE) == 1
    assert _INCHEON_RACE not in calls
    # Name/source are the behavior under test. The address still mirrors the
    # unchanged fail-closed gate, which scans every event node (including the
    # related Incheon one); that leak is explicitly out of scope here.
    assert [tuple(row) for row in db.execute(
        'SELECT name,category,address,status FROM seed_candidates')] == [
        ('HYROX Seoul', 'wellness_event', 'Incheon', 'promoted')]
    assert [tuple(row) for row in db.execute(
        'SELECT source_url,fetch_url,official FROM seed_candidate_sources')] == [
        (_SEOUL_RACE, _SEOUL_RACE, 0)]


def test_hyrox_events_event_url_on_other_page_does_not_name_detail(state, monkeypatch):
    _, _, db = state
    related = {'@type': 'SportsEvent', 'name': 'Fixture Incheon', 'location': 'Incheon',
               'url': _INCHEON_RACE}
    detail = structured_page('<h1>HYROX Seoul</h1>', {'@graph': [
        {'@type': 'WebPage', '@id': _SEOUL_RACE}, related]})
    calls = transport(monkeypatch, {
        _RACES: response(body=f'<a href="{_SEOUL_RACE}">Race</a>'),
        _SEOUL_RACE: detail,
    })
    assert invoke(state, ['directories'])['promoted'] == 1
    assert calls.count(_SEOUL_RACE) == 1
    assert [tuple(row) for row in db.execute(
        'SELECT name,status FROM seed_candidates')] == [('HYROX Seoul', 'promoted')]


def test_hyrox_events_generic_heading_creates_no_candidate(state, monkeypatch):
    calls = transport(monkeypatch, {
        _RACES: response(body=f'<a href="{_SEOUL_RACE}">Race</a>'),
        _SEOUL_RACE: structured_page('<h1>Home</h1>', {'@type': 'SportsEvent', 'location': 'Seoul'}),
    })
    assert invoke(state, ['directories'])['promoted'] == 0
    assert _SEOUL_RACE in calls
    assert_no_seed_rows(state[2])


@pytest.mark.parametrize('anchor', [False, True])
@pytest.mark.parametrize('array', [False, True])
def test_hyrox_events_denied_list_item_creates_no_listing_source(state, monkeypatch, anchor, array):
    ref = {'@id': '#entry'}
    listing = structured_page('<h1>Race listing</h1>' + (f'<a href="{_SEOUL_RACE}">Race</a>' if anchor else ''),
                              {'@type': 'ListItem', 'url': _SEOUL_RACE, 'item': [ref] if array else ref},
                              {'@id': '#entry', '@type': 'SportsEvent', 'name': 'Fixture Seoul', 'location': 'Seoul'})
    calls = transport(monkeypatch, {
        _RACES: listing,
        _SEOUL_RACE: structured_page('<h1>Fixture Seoul</h1>', {'@type': 'SportsEvent', 'location': 'Rome'}),
    })
    assert invoke(state, ['directories'])['promoted'] == 0
    assert calls.count(_SEOUL_RACE) == 1
    assert_no_seed_rows(state[2])


@pytest.mark.parametrize('anchor', [False, True])
def test_hyrox_events_list_item_array_promotes_one_detail_source(state, monkeypatch, anchor):
    _, _, db = state
    listing = structured_page('<h1>Race listing</h1>' + (f'<a href="{_INCHEON_RACE}">Race</a>' if anchor else ''),
                              {'@type': 'ListItem', 'url': _INCHEON_RACE, 'item': [{'@id': '#entry'}]},
                              {'@id': '#entry', '@type': 'SportsEvent', 'name': 'Fixture Incheon'})
    calls = transport(monkeypatch, {
        _RACES: listing,
        _INCHEON_RACE: structured_page(
            '<h1>Fixture Incheon</h1><data itemprop="addressCountry" value="KR"></data>',
            {'@graph': [
                {'@id': '#event', '@type': 'SportsEvent'},
                {'@id': f'{_INCHEON_RACE}#event', 'location': '#place'},
                {'@id': '#place', 'name': 'Incheon', 'address': {'@id': '#postal'}},
                {'@id': '#postal', 'addressLocality': 'Incheon', 'addressCountry': 'KR'},
            ]},
        ),
    })
    assert invoke(state, ['directories'])['promoted'] == 1
    assert calls.count(_INCHEON_RACE) == 1
    assert [tuple(row) for row in db.execute('SELECT name,category,address,status FROM seed_candidates')] == [
        ('Fixture Incheon', 'wellness_event', 'KR, Incheon', 'promoted')]
    assert [tuple(row) for row in db.execute(
        'SELECT source_url,fetch_url,official FROM seed_candidate_sources')] == [
        (_INCHEON_RACE, _INCHEON_RACE, 0)]


@pytest.mark.parametrize('target', ['missing', 'conflicting'])
def test_hyrox_events_list_item_requires_one_detail_target(state, monkeypatch, target):
    event = {'@id': '#entry', '@type': 'SportsEvent', 'name': 'Fixture Incheon', 'location': 'Incheon'}
    entry = {'@type': 'ListItem', 'item': [{'@id': '#entry'}]}
    if target == 'conflicting':
        entry['url'] = _SEOUL_RACE
        event['url'] = _INCHEON_RACE
    calls = transport(monkeypatch, {_RACES: structured_page('<h1>Race listing</h1>', [entry, event])})
    assert invoke(state, ['directories'])['promoted'] == 0
    assert _SEOUL_RACE not in calls and _INCHEON_RACE not in calls
    assert_no_seed_rows(state[2])


@pytest.mark.parametrize('path, promoted', [
    ('/ko-kr/event/fixture-%53EOUL', 1),
    ('/ko-kr/event/fixture-seoulite', 0),
    ('/event/fixture-london', 0),
])
def test_hyrox_events_standalone_entry_requires_whole_slug_tokens_on_both_urls(
        state, monkeypatch, path, promoted):
    detail = 'https://hyrox.com' + path
    calls = transport(monkeypatch, {
        _RACES: structured_page('<h1>Race listing</h1>', {'@type': 'Event', 'url': _SEOUL_RACE}),
        _SEOUL_RACE: response(302, Location=detail),
        detail: response(body='<h1>Fixture race</h1>'),
    })
    assert invoke(state, ['directories'])['promoted'] == promoted
    assert (detail in calls) == bool(promoted)
    if not promoted:
        assert_no_seed_rows(state[2])


@pytest.mark.parametrize('markup, ownership', [
    ('<title>Fixture Gym</title><main>Gym Address: Seoul', 'venue_name_and_host'),
    ('<main><h1>Fixture Gym</h1><ul><li><address>Seoul</address></li></ul>', 'venue_name_and_address'),
], ids=['title-main', 'heading-address'])
def test_hyrox_gym_keeps_generic_directory_identity_and_official_homepage(state, monkeypatch, markup, ownership):
    _, _, db = state
    listing = 'https://hyrox.com/find-a-gym/'
    detail = listing + 'fixture'
    owned = 'https://fixturegym.test/'
    calls = transport(monkeypatch, {
        listing: response(body=f'<main><a href="{detail}">Fixture Gym</a></main>'),
        detail: response(body=markup + f'<p>Website <a href="{owned}">Fixture Gym</a></p></main>'),
        owned: page('Fixture Gym', 'Seoul', kind='ExerciseGym'),
    })
    assert invoke(state, ['directories'])['promoted'] == 1
    assert detail in calls and owned in calls
    assert [tuple(row) for row in db.execute(
        'SELECT name,category,address,source_kind,source_url,official_domain,status FROM seed_candidates')] == [
        ('Fixture Gym', 'gym', 'Seoul', 'directories', detail, 'fixturegym.test', 'promoted')]
    assert {tuple(row) for row in db.execute(
        'SELECT source_url,fetch_url,official,ownership_evidence FROM seed_candidate_sources')} == {
        (detail, detail, 0, None), (detail, owned, 1, ownership)}


@pytest.mark.parametrize('column', ['candidate_source', 'evidence_source', 'evidence_fetch'])
@pytest.mark.parametrize('rejected_side', ['requested', 'final'])
def test_hyrox_events_replay_guard_checks_both_urls_after_fetch(state, monkeypatch, tmp_path, column, rejected_side):
    settings, clock, db = state
    old_race = ('https://hyrox.com/ko-KR/event/FIXTURE-SEOUL/?lang=ko' if rejected_side == 'requested'
                else 'https://hyrox.com/en-US/event/RENAMED-SEOUL/?lang=en')
    initial = Observation('Fixture old race', 'wellness_event', 'directories', _RACES,
                          fetch_url=_RACES, record_key='fixture-race')
    with db:
        assert Candidates(db, clock, profile=settings.profile).record(initial)['promoted'] == 1
        db.execute("UPDATE seed_candidates SET status='rejected', reject_reason='foreign_listing'")
        if column == 'candidate_source':
            db.execute('UPDATE seed_candidates SET source_url=?', (old_race,))
        elif column == 'evidence_source':
            db.execute('UPDATE seed_candidate_sources SET source_url=?', (old_race,))
        else:
            db.execute('UPDATE seed_candidate_sources SET fetch_url=?', (old_race,))
    before = candidate_state(db)
    calls = transport(monkeypatch, {
        _RACES: response(body=f'<a href="{_SEOUL_RACE}">Race</a>'),
        _SEOUL_RACE: response(302, Location=_RENAMED_RACE),
        _RENAMED_RACE: structured_page('<h1>Fixture race</h1>', {
            '@type': 'SportsEvent', 'address': {'addressLocality': 'Seoul', 'addressCountry': 'KR'}}),
    })
    with closing(connect(settings.data_dir / 'active.sqlite3')) as reopened:
        cid = reopened.execute('SELECT id FROM seed_candidates').fetchone()[0]
        store = Candidates(reopened, clock, profile=settings.profile)
        with reopened:
            assert not store.record(replace(initial, name='Fixture renamed'))
            assert not store.record(replace(initial, record_key='other-source', candidate_id=cid))
        assert invoke((settings, clock, reopened), ['directories'])['promoted'] == 0
        assert _SEOUL_RACE in calls and _RENAMED_RACE in calls
        assert candidate_state(reopened) == before and not promoted_rows(reopened)

    fresh = replace(settings, data_dir=tmp_path / 'fresh')
    with closing(connect(fresh.data_dir / 'active.sqlite3')) as fresh_db:
        assert invoke((fresh, clock, fresh_db), ['directories'])['promoted'] == 1
        assert [tuple(row) for row in fresh_db.execute(
            'SELECT source_url,fetch_url,official FROM seed_candidate_sources')] == [
            (_RENAMED_RACE, _RENAMED_RACE, 0)]


def test_promoted_targets_manual_suppression_and_slash_handoff(env, monkeypatch, tmp_path):
    settings, clock, db = env
    enable_qwen(monkeypatch)
    active = Settings(data_dir=settings.active_dir)
    good = 'https://venue.example.test/sauna/'
    suppressed = 'https://unlisted.example.test/venue'
    store = Candidates(db, clock, profile=active.profile)
    with db:
        store.record(Observation('Seed Spa A', 'spa', 'tavily', good, fetch_url=good))
        store.record(Observation('Box B', 'gym', 'tavily', suppressed, fetch_url=suppressed))
    authorization = assemble_targets(settings, now=clock.now(), testing=True)['authorization']
    disabled = next(target for target in authorization if target['name'] == 'Box B')
    manual = settings.data_dir / 'web_targets.json'
    manual.write_text(json.dumps({'schema_version': 1, 'targets': [{
        'enabled': False, 'venue_id': disabled['venue_id'], 'venue_key': disabled['venue_key']}]}))
    calls = transport(monkeypatch, {good: page('Seed Spa A', raw='Visitor information. ' * 8)})
    result = service.run_web(settings, clock=clock, qwen_session=Model(), testing=True)
    assert result['success'] and calls == [good]
    override = tmp_path / 'explicit.json'
    url = 'https://other.test/sauna'
    override.write_text(json.dumps({'schema_version': 1, 'targets': [
        {'venue_id': 'explicit', 'venue_key': 'explicit', 'name': 'Spa C', 'official_urls': [url]}
    ]}))
    assert service.run_web(settings, targets_path=override, clock=clock, qwen_session=Model(), testing=True)['success']
    assert calls == [good, url]


def test_known_venue_public_source_policy_leaves_gap_unverified(state, monkeypatch):
    from hanset_active.gaps import ensure_gaps
    from hanset_active.search import discover_known_venue
    from hanset_active.venues import upsert_venue

    _, clock, db = state
    monkeypatch.setenv('TAVILY_API_KEY', 'fixture-tavily-marker')
    vid = upsert_venue(db, 'Seed Spa A', city='Seoul')
    ensure_gaps(db, vid, clock=clock)
    with db:
        db.execute('UPDATE venues SET name=?, website=? WHERE venue_id=?', ('런포트 Box B', _BLOG, vid))
    outcome = discover_known_venue(db, vid, 'price_day_pass', clock=clock, public_source=True,
                                  transport=lambda *a, **k: Response({'results': [{'url': _BLOG}]}))
    assert not outcome.leads and outcome.reason == 'tavily_venue_excluded'
    assert discover_known_venue(db, vid, 'price_day_pass', clock=clock).reason == 'tavily_venue_excluded'


def test_declined_listing_keeps_official_evidence_internal(env, monkeypatch):
    settings, clock, db = env
    enable_qwen(monkeypatch)
    url = 'https://runport.example.test/sauna'
    store = Candidates(db, clock, profile=Settings(data_dir=settings.active_dir).profile)
    with db:
        store.record(Observation('RUNPORT Box B', 'gym', 'tavily', url, fetch_url=url,
                                 ownership='venue_name_and_host', single_venue=True))
    target, = assemble_targets(settings, now=clock.now(), testing=True)['authorization']
    assert target['official_urls'] == [url]
    calls = transport(monkeypatch, {url: page('RUNPORT Box B', raw='Details for visitors. ' * 8)})
    assert service.run_web(settings, clock=clock, qwen_session=Model(), testing=True)['collected']
    assert calls == [url]
    with closing(claim_connect(settings.data_dir)) as receipts:
        assert [tuple(row) for row in receipts.execute('SELECT source_type,rights FROM claims')] == [
            ('own_site', 'internal_review_only')]
        assert not receipts.execute('SELECT 1 FROM web_change_observations').fetchone()
    assert not (settings.data_dir / 'watchlist-proposals.json').exists()


def test_worldwide_listing_site_loses_official_seed_ownership(state, tmp_path, monkeypatch):
    """A venue website on a worldwide listing domain must not seed every venue on earth."""
    from hanset_active.discover import listings
    settings, clock, db = state
    approved = tmp_path / 'origins.json'
    approved.write_text(json.dumps(['https://worldlist.test/']))
    seed(db, approved_sources=approved, clock=clock)
    local = 'https://worldlist.test/sauna/seoul-seed-spa'
    foreign = [f'https://worldlist.test/sauna/foreign-{n}' for n in range(60)]
    urlset = '<urlset>' + ''.join(f'<url><loc>{u}</loc></url>' for u in [local, *foreign]) + '</urlset>'
    routes = {'https://worldlist.test/robots.txt': response(404),
              'https://worldlist.test/sitemap.xml': response(body=urlset, content_type='application/xml'),
              local: page('Seed Spa Seoul', _ADDRESS)}
    routes.update({u: page(f'Faraway Sauna {chr(65 + n // 26)}{chr(65 + n % 26)}', f'{n} Example Street, Springfield')
                   for n, u in enumerate(foreign)})
    calls = transport(monkeypatch, routes)
    result = invoke(state, ['sitemaps'])
    assert result['sources']['sitemaps']['status'] == 'ok'
    walked = [u for u in calls if '/sauna/' in u]
    assert len(walked) <= 33  # the walk stops at the first checkpoint after detection
    assert listings.known(db) == {'worldlist.test'}
    assert db.execute('SELECT count(*) FROM seed_candidate_sources WHERE official=1').fetchone()[0] == 0
    rejected = db.execute("SELECT count(*) FROM seed_candidates WHERE reject_reason='foreign_listing'").fetchone()[0]
    assert rejected > listings.FOREIGN_NAME_LIMIT
    assert db.execute("SELECT count(*) FROM seed_candidates WHERE status='promoted' AND name LIKE 'Faraway%'").fetchone()[0] == 0
    row = db.execute("""SELECT c.status, c.official_domain, s.fetch_url, s.label_status FROM seed_candidates c
                        JOIN seed_candidate_sources s ON s.candidate_id=c.id WHERE c.name='Seed Spa Seoul'""").fetchone()
    assert tuple(row) == ('promoted', None, local, 'source_claim')
    calls.clear()
    clock.sleep(7200)
    invoke(state, ['sitemaps'])
    assert not [u for u in calls if 'worldlist.test' in u]


def test_listing_refresh_demotes_existing_worldwide_seeds(state):
    from hanset_active.discover import listings
    settings, clock, db = state
    store = Candidates(db, clock, profile=settings.profile, testing=True)
    with db:
        for n in range(listings.FOREIGN_NAME_LIMIT + 2):
            url = f'https://atlas.test/gyms/box-{n}'
            store.record(Observation(f'Faraway Box {n}', 'crossfit_box', 'sitemaps', url, fetch_url=url,
                                     ownership='venue_page_on_known_site', single_venue=True))
        store.record(Observation('Own Spa', 'spa', 'sitemaps', _OWN, fetch_url=_OWN,
                                 ownership='venue_page_on_known_site', single_venue=True))
    assert listings.refresh(db, clock) == {'atlas.test'}
    assert listings.refresh(db, clock) == {'atlas.test'}  # remembered after demotion
    statuses = dict(db.execute('SELECT name, status FROM seed_candidates').fetchall())
    assert statuses.pop('Own Spa') == 'promoted'
    assert set(statuses.values()) == {'rejected'}
    assert db.execute("SELECT official_domain FROM seed_candidates WHERE name='Own Spa'").fetchone()[0] == 'seedspa.test'


@pytest.mark.parametrize('path,expected', [
    ('/en-vc/pages/store-wellness-policies', True), ('/zh-hant-cn/pages/a', True), ('/de-ch/', True),
    ('/fr/theme/spa-hotels', True), ('/jp/facility-service/sauna', True), ('/products/wellness-bra', True),
    ('/en-us/collections/move', True), ('/sitemap_products_1.xml', True),
    ('/ko-kr/pages/spa', False), ('/en-kr/pages/spa', False), ('/kr/group/sauna', False), ('/ko/spa', False),
    ('/en/facilities/sauna', False), ('/sauna', False), ('/spa/seoul', False), ('/id/123/sauna', False),
    ('/sitemap_pages_1.xml', False), ('/', False),
])
def test_non_venue_path_rules(path, expected):
    from hanset_active.discover import listings
    assert listings.non_venue_path(path) is expected


def test_global_brand_walk_skips_foreign_locales_and_shop_pages(state, tmp_path, monkeypatch):
    """A global brand site seeds only its Korean/default venue pages, not 100 locale copies or products."""
    settings, clock, db = state
    approved = tmp_path / 'origins.json'
    approved.write_text(json.dumps(['https://brand.test/']))
    seed(db, approved_sources=approved, clock=clock)
    locales = ['en-us', 'en-vc', 'zh-hant-cn', 'de-ch', 'fr', 'ko-kr']
    index = '<sitemapindex>' + ''.join(
        f'<sitemap><loc>https://brand.test/{loc}/sitemap_pages_1.xml</loc></sitemap>' for loc in locales) + (
        '<sitemap><loc>https://brand.test/sitemap_products_1.xml</loc></sitemap></sitemapindex>')
    korean_page = 'https://brand.test/ko-kr/pages/wellness-club-seoul'
    routes = {'https://brand.test/robots.txt': response(404),
              'https://brand.test/sitemap.xml': response(body=index, content_type='application/xml'),
              'https://brand.test/sitemap_products_1.xml': response(
                  body='<urlset><url><loc>https://brand.test/products/wellness-bra</loc></url></urlset>',
                  content_type='application/xml'),
              korean_page: page('Brand Wellness Club Seoul', _ADDRESS)}
    for loc in locales:
        pages = [f'https://brand.test/{loc}/pages/wellness-club-seoul' if loc == 'ko-kr'
                 else f'https://brand.test/{loc}/pages/store-wellness-policies',
                 f'https://brand.test/{loc}/products/wellness-bra']
        routes[f'https://brand.test/{loc}/sitemap_pages_1.xml'] = response(
            body='<urlset>' + ''.join(f'<url><loc>{u}</loc></url>' for u in pages) + '</urlset>',
            content_type='application/xml')
        for u in pages:
            routes.setdefault(u, page('Wellness Bra' if 'products' in u else 'Store Wellness Policies', ''))
    calls = transport(monkeypatch, routes)
    result = invoke(state, ['sitemaps'])
    assert result['sources']['sitemaps']['status'] == 'ok'
    fetched = [u for u in calls if 'brand.test' in u]
    assert not [u for u in fetched if '/products/' in u or 'sitemap_products' in u]
    assert not [u for u in fetched if any(f'/{loc}/' in u for loc in locales if loc != 'ko-kr')]
    assert korean_page in fetched
    names = {row[0] for row in db.execute('SELECT name FROM seed_candidates')}
    assert 'Wellness Bra' not in names and 'Store Wellness Policies' not in names


def test_refresh_demotes_existing_shop_and_foreign_locale_seeds(state):
    from hanset_active.discover import listings
    settings, clock, db = state
    store = Candidates(db, clock, profile=settings.profile, testing=True)
    junk = ['https://brand.test/en-vc/products/wellness-bra', 'https://brand.test/products/wellness-bra-2',
            'https://brand.test/zh-hant-cn/pages/move-into-wellness']
    with db:
        for n, url in enumerate(junk):
            store.record(Observation(f'Wellness Item {n}', 'spa', 'sitemaps', url, fetch_url=url,
                                     ownership='venue_page_on_known_site', single_venue=True))
        store.record(Observation('Own Spa', 'spa', 'sitemaps', _OWN, fetch_url=_OWN,
                                 ownership='venue_page_on_known_site', single_venue=True))
    listings.refresh(db, clock)
    listings.refresh(db, clock)  # idempotent
    statuses = dict(db.execute('SELECT name, status FROM seed_candidates').fetchall())
    assert statuses.pop('Own Spa') == 'promoted'
    assert set(statuses.values()) == {'rejected'}
    assert {r[0] for r in db.execute("SELECT reject_reason FROM seed_candidates WHERE status='rejected'")} == {
        listings.NON_VENUE_REASON}
    assert db.execute("SELECT count(*) FROM seed_candidate_sources WHERE fetch_url LIKE '%brand.test%'").fetchone()[0] == 0
    # Rows are demoted, not deleted (auditable).
    assert db.execute('SELECT count(*) FROM seed_candidate_sources').fetchone()[0] == 4
