"""Synthetic Finder decisions, temporary ledgers and offline request guards."""
from contextlib import closing
import json

import pytest

from hanset_active.collect import plan, published_priority, runtime, service
from hanset_active.collect.official_review import excluded_host
from hanset_active.collect.targets import target_fingerprint
from hanset_active.fetcher import FetchResult
from tests.active_bot.test_collect_plan import env, save_targets, venue
from tests.active_bot.test_collect_subpages import html
from tests.active_bot.test_collect_targets import assembly, eligible
from tests.active_bot.test_collect_unchanged import seed_history


@pytest.fixture(autouse=True)
def finder(monkeypatch):
    monkeypatch.delenv('HANSET_COLLECT_PROMOTION_POLICY', raising=False)
    monkeypatch.delenv('DEEPSEEK_API_KEY', raising=False)
    monkeypatch.setattr(published_priority, '_published', lambda _, **kwargs: {
        'both': dict(price_verified=False, sunday_verified=False),
        'single': dict(price_verified=True, sunday_verified=False),
        'complete': dict(price_verified=True, sunday_verified=True),
    })


def register(env, *entries):
    settings, _, db = env
    mapping, approvals = {}, []
    for target, slug in entries:
        vid, key = plan.identity(target)
        url = target['urls'][0]
        with db:
            db.execute('UPDATE venues SET website=? WHERE venue_id=?', (url, vid))
        mapping[vid] = dict(venue_key=key, site_slug=slug)
        approvals.append(dict(venue_id=vid, venue_key=key, source_url=url, source_kind='web',
                              domain_boundary_reviewed=True, registrable_domain=url.split('/')[2],
                              document_origin_group='fixture', approved_at='2026-10-01'))
    (settings.data_dir / 'site_slug_map.json').write_text(json.dumps(mapping))
    (settings.data_dir / 'promotion_policy.json').write_text(json.dumps(dict(schema_version=1, approvals=approvals)))


def test_priority_precedes_cap_without_active_gaps(env):
    settings, clock, db = env
    for n in range(101):
        eligible(db, n, website=f'https://venue{n}.example/hours')
    one, both, complete = [venue(db, n) for n in range(101, 104)]
    register(env, (one, 'single'), (both, 'both'), (complete, 'complete'))
    result = assembly(env)
    assert len(result['targets']) == 100 and len(result['authorization']) == 103
    assert [plan.identity(t) for t in result['targets'][:2]] == [plan.identity(both), plan.identity(one)]
    assert result['published_gaps'][plan.identity(one)].missing == {'sunday'}
    assert plan.identity(complete) not in result['published_gaps']
    output = plan.run_plan(settings, clock=clock, ranking='local', testing=True)
    saved = json.loads((settings.data_dir / 'plans' / (output['day'] + '.json')).read_text())
    assert plan.validate_plan(saved, output['day'])


def test_unapproved_gap_without_active_gaps_keeps_inventory_but_no_plan_slot(env):
    settings, _, db = env
    held = venue(db, 0)
    register(env, (held, 'both'))
    (settings.data_dir / 'promotion_policy.json').unlink()
    ordinary = [eligible(db, n, website=f'https://venue{n}.example/hours') for n in range(1, 101)]

    result = assembly(env)
    assert result['published_gaps'][plan.identity(held)].hold == 'published_unapproved'
    assert list(map(plan.identity, result['authorization'])) == list(map(plan.identity, [held, *ordinary]))
    assert list(map(plan.identity, result['targets'])) == list(map(plan.identity, ordinary))
    assert not result['snapshot'][2]['derived_truncated']


def test_replay_and_unchanged_cannot_demote_official_jobs(env, monkeypatch):
    settings, clock, db = env
    ordinary, one, both = [venue(db, n) for n in range(3)]
    root = both['urls'][0]
    both['urls'].append('https://venue2.example/other')
    save_targets(settings.data_dir / 'web_targets.json', [ordinary, one, both])
    before = assembly(env)
    plan.run_plan(settings, clock=clock, ranking='local', testing=True)
    register(env, (one, 'single'), (both, 'both'))
    after = assembly(env)
    assert list(map(target_fingerprint, before['authorization'])) == list(map(target_fingerprint, after['authorization']))
    seed_history(settings, root, clock)
    child = 'https://venue2.example/prices'
    with closing(runtime.connect(settings.active_dir)) as ledger:
        runtime.retry_web(ledger, {**both, 'requested_url': child, 'url': child, 'parent_url': root},
                          clock, 'pending_fetch')
    calls = []

    def fetch(self, url, *, url_allowed, **kwargs):
        assert url_allowed(url)
        calls.append(url)
        if url == root:
            assert not any(url_allowed(other) for other in (
                child, both['urls'][1], 'https://booking.com/visit', 'https://blog.venue2.example/hours'))
            return FetchResult(url, 'ok', status=200, content_type='text/html',
                               content=html('<a href="/prices">Prices</a>', text=''))
        return FetchResult(url, 'blocked', status=403)

    monkeypatch.setattr(service.Fetcher, 'fetch', fetch)
    service.run_web(settings, clock=clock, testing=True)
    assert calls == [root, one['urls'][0], ordinary['urls'][0]]


@pytest.mark.parametrize('mode', ['search', 'revoked', 'ambiguous', 'disabled', 'closed', 'unavailable'])
def test_held_gap_never_fetches_or_searches(env, monkeypatch, mode):
    settings, clock, db = env
    item = venue(db, 1, state='closed' if mode == 'closed' else 'active')
    register(env, (item, 'both'))
    if mode == 'ambiguous':
        register(env, (item, 'both'), (venue(db, 2), 'both'))
    if mode == 'search':
        with db:
            db.execute('UPDATE venues SET website=NULL')
        item.update(urls=[], tavily=dict(venue_id=item['venue_id'], field='hours'))
    if mode == 'revoked':
        (settings.data_dir / 'promotion_policy.json').unlink()
    if mode == 'unavailable':
        def fail(_, **kwargs):
            raise ValueError('private detail')
        monkeypatch.setattr(published_priority, '_published', fail)
    path = settings.data_dir / 'web_targets.json'
    save_targets(path, [item])
    if mode == 'disabled':
        data = json.loads(path.read_text())
        data['targets'][0]['enabled'] = False
        path.write_text(json.dumps(data))
    result = assembly(env)
    assert result['db_status'] == 'ok'
    if mode == 'disabled':
        assert not result['targets']
    else:
        assert result['targets_status'] == 'ok'
    assert not any(g.urls for g in result['published_gaps'].values())
    if mode == 'unavailable':
        assert result['snapshot'][2]['published_inputs_unavailable']
    def forbidden(*args, **kwargs):
        pytest.fail('held venue attempted I/O')
    monkeypatch.setattr(service.Fetcher, 'fetch', forbidden)
    service.run_web(settings, clock=clock, testing=True, search=forbidden)


@pytest.mark.parametrize('host', ['korean.visitseoul.net', 'booking.com', 'agoda.com', 'news.example',
                                  'blog.example', 'naver.com', 'instagram.com', 'ko.wikipedia.org'])
def test_platforms_never_qualify(host):
    assert excluded_host(host)


@pytest.mark.parametrize('location', ['https://booking.com/venue', '/unapproved', 'https://blog.venue1.example/'])
def test_redirect_is_stopped_before_transport(env, monkeypatch, location):
    from types import SimpleNamespace

    settings, clock, db = env
    item = venue(db, 1)
    register(env, (item, 'both'))
    requests = []

    def request(self, url, kind, **kwargs):
        requests.append(url)
        return SimpleNamespace(status_code=302, headers={'Location': location}), b'', '', ''

    monkeypatch.setattr(service.Fetcher, '_request', request)
    service.run_web(settings, clock=clock, testing=True)
    assert requests == item['urls']


def test_no_implicit_approval_for_duplicate_owner_or_mismatched_key(env):
    settings, _, db = env
    item = venue(db, 1)
    register(env, (item, 'both'))
    assert assembly(env)['published_gaps'][plan.identity(item)].tier == 0
    venue(db, 2)
    with db:
        db.execute('UPDATE venues SET website=?', (item['urls'][0],))
    assert not assembly(env)['published_gaps'][plan.identity(item)].urls
    register(env, ({**item, 'venue_key': 'different'}, 'both'))
    result = assembly(env)
    assert not result['targets']
    assert plan.identity(item) not in result['published_gaps']


def test_db_recovery_cannot_authorize_manual_declaration(env, monkeypatch):
    settings, clock, db = env
    item = venue(db, 1)
    register(env, (item, 'both'))
    save_targets(settings.data_dir / 'web_targets.json', [item])

    def unavailable(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(plan, '_readonly', unavailable)
    monkeypatch.setattr(service.Fetcher, 'fetch', lambda *a, **kw: pytest.fail('unverified request'))
    assert assembly(env)['targets']
    service.run_web(settings, clock=clock, testing=True)
