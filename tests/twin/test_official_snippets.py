import csv
import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from hanset_active.util.hashing import content_hash
from hanset_active.util.timeutil import FakeClock
from hanset_twin import snippets, stages, store
from hanset_twin.cli import main
from tests.twin.test_twin import CSV_HEAD, env, hours_facts  # noqa: F401 (fixture)

BRANCH = 'Sauna Alpha'
URL = 'https://hotel-alpha.example/sauna'
CHECKED = '2026-10-20'


def write_branches(path, *branches):
    with path.open('w', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, fieldnames=CSV_HEAD.strip().split(','))
        writer.writeheader()
        writer.writerows(branches)


def snippet(quote='Sauna 06:00-22:00', **overrides):
    return dict({'branch': BRANCH, 'source_url': URL, 'checked_at': CHECKED,
                 'quote': quote, 'page_sha256': content_hash(quote)}, **overrides)


def write_snippets(path, *snippets):
    path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in snippets), encoding='utf-8')


def test_own_site_snippet_closes_hours_placeholder_and_keeps_provenance(env, tmp_path):
    _, db, run, csv_path = env
    write_branches(csv_path, {'name': BRANCH, 'website': 'https://www.hotel-alpha.example'})
    path = tmp_path / 'operator.jsonl'
    assert run(snippets_path=path)[1] == 'ok'
    placeholder = db.execute("SELECT fact_id FROM facts WHERE attribute='open_hours' AND status='unverified'").fetchone()[0]

    evidence = snippet()
    write_snippets(path, evidence, snippet('Sauna admission age 16+'))
    assert run(snippets_path=path)[1] == 'ok'
    (fact,) = hours_facts(db)
    assert (fact['status'], fact['source_type'], fact['effective_to']) == ('fact', 'own_site', None)
    assert json.loads(fact['value_json']) == '06:00-22:00'
    assert fact['source_url'] == URL and fact['quote'] == evidence['quote']
    assert fact['collected_at'] == CHECKED + 'T00:00:00+09:00'
    assert json.loads(fact['evidence_locator']) == {
        'file': 'operator.jsonl', 'line': 1, 'checked_at': CHECKED,
        'page_sha256': evidence['page_sha256'], 'char_offsets': [6, 17],
    }
    assert tuple(db.execute('SELECT closed_reason, superseded_by FROM facts WHERE fact_id=?', (placeholder,)).fetchone()) == (
        'evidence_found', fact['fact_id'])
    assert tuple(db.execute("SELECT subject_ref, observed_at FROM candidates WHERE field='hours'").fetchone()) == (
        'csv:' + BRANCH, fact['collected_at'])
    assert db.execute("SELECT value_json FROM facts WHERE attribute='min_age' AND status='fact'").fetchone()[0] == '16'


def test_same_page_quotes_form_one_bath_list_and_withdraw_on_reextract(env, tmp_path):
    _, db, run, csv_path = env
    write_branches(csv_path, {'name': BRANCH, 'website': URL})
    path = tmp_path / 'snippets.jsonl'
    sauna = snippet('건식 사우나, 습식 사우나')
    baths = snippet('냉탕 16℃, 온탕', source_url=URL + '/?utm_source=example#facilities',
                    checked_at='2026-10-21')
    write_snippets(path, sauna, baths)
    assert run(snippets_path=path)[1] == 'ok'
    (item,) = db.execute("SELECT * FROM work_items WHERE origin='official_snippet'").fetchall()
    assert item['canonical_url'] == URL
    assert item['fetched_at'] == '2026-10-21T00:00:00+09:00'
    (candidate,) = db.execute("SELECT * FROM candidates WHERE field='bath_composition'").fetchall()
    assert candidate['item_id'] == item['item_id']
    assert json.loads(candidate['value_json']) == ['건식', '냉탕', '습식', '온탕']
    assert candidate['quote'] == sauna['quote']
    assert json.loads(candidate['locator'])['lines'] == [1, 2]
    (fact,) = db.execute("SELECT * FROM facts WHERE attribute='bath_list' AND status='fact'").fetchall()
    assert fact['value_json'] == candidate['value_json']
    presence = {row['kind']: (row['quote'], json.loads(row['evidence_locator'])['line']) for row in db.execute('''
        SELECT e.kind, f.quote, f.evidence_locator FROM facts f JOIN entities e USING(entity_id)
        WHERE f.attribute='exists' AND f.status='fact' AND f.effective_to IS NULL''')}
    assert presence == {'dry_sauna': (sauna['quote'], 1), 'wet_sauna': (sauna['quote'], 1),
                        'cold_plunge': (baths['quote'], 2), 'warm_bath': (baths['quote'], 2)}
    assert not db.execute("SELECT 1 FROM conflicts WHERE reason='same_source_multiple_values'").fetchone()

    write_snippets(path, sauna)
    stages.reextract(stages.Ctx(db, None, csv_path=csv_path, snippets_path=path, run_id='reextract'))
    assert db.execute('SELECT closed_reason FROM facts WHERE fact_id=?', (fact['fact_id'],)).fetchone()[0] == 'evidence_removed'
    (remaining,) = db.execute("SELECT value_json FROM facts WHERE attribute='bath_list' AND effective_to IS NULL").fetchall()
    assert json.loads(remaining['value_json']) == ['건식', '습식']
    assert not db.execute("SELECT 1 FROM conflicts WHERE reason='same_source_multiple_values'").fetchone()


def test_page_identity_and_content_hash_ignore_row_order(tmp_path):
    path = tmp_path / 'snippets.jsonl'
    first = snippet()
    second = snippet('Sauna admission age 16+', source_url=URL + '?utm_source=example')
    write_snippets(path, first, second)
    ((item_id, item),) = snippets.load(path).items()
    write_snippets(path, second, first)
    ((reordered_id, reordered),) = snippets.load(path).items()
    assert (reordered_id, reordered.content_hash) == (item_id, item.content_hash)
    second['page_sha256'] = content_hash('Updated page text')
    write_snippets(path, first, second)
    ((updated_id, updated),) = snippets.load(path).items()
    assert updated_id == item_id
    assert updated.content_hash != item.content_hash


def test_malformed_lines_are_rejected_individually_and_duplicate_values_collapse(env, tmp_path):
    _, db, run, csv_path = env
    write_branches(csv_path, {'name': BRANCH, 'website': URL})
    path = tmp_path / 'snippets.jsonl'
    invalid = snippet(page_sha256='')
    write_snippets(path, invalid, invalid, snippet(), snippet('Sauna hours 06:00-22:00'))
    with path.open('a', encoding='utf-8') as stream:
        stream.write('{\n')
    assert run(snippets_path=path)[1] == 'ok'
    (hours,) = db.execute("SELECT * FROM candidates WHERE field='hours' AND verdict='accepted'").fetchall()
    assert json.loads(hours['locator'])['line'] == 3
    rejected = db.execute("SELECT * FROM candidates WHERE field='snippet' AND verdict='rejected'").fetchall()
    assert {json.loads(row['locator'])['line']: (row['item_id'] == hours['item_id'], row['verdict_reason'])
            for row in rejected} == {1: (True, 'invalid_page_sha256'), 2: (True, 'invalid_page_sha256'),
                                     5: (False, 'invalid_snippet')}
    assert len(hours_facts(db)) == 1


def test_exact_active_store_branch_resolves_using_its_website(env, tmp_path):
    active, db, run, _ = env
    name = 'Active Spa'
    active.venue('active-spa::', name, 'https://www.hotel-alpha.example')
    path = tmp_path / 'snippets.jsonl'
    write_snippets(path, snippet(branch=name), snippet(branch=name.lower()))
    assert run(snippets_path=path)[1] == 'ok'
    resolved = db.execute("SELECT subject_ref, source_type, verdict FROM candidates WHERE field='hours'").fetchone()
    assert tuple(resolved) == ('active:active-spa::', 'own_site', 'accepted')
    assert db.execute("SELECT verdict_reason FROM candidates WHERE field='snippet'").fetchone()[0] == 'unknown_branch'
    (fact,) = hours_facts(db)
    assert fact['status'] == 'fact'


@pytest.mark.parametrize('website, source_url, evidence_url, status', [
    ('https://hotel-alpha.example', '', 'https://directory.example/sauna', 'source_claim'),
    ('https://hotel-alpha.example', 'https://directory.example', 'https://directory.example/sauna', 'source_claim'),
    ('https://portal.example', '', 'https://portal.example/sauna', 'source_claim'),
    ('', 'https://hotel-alpha.example', URL, 'source_claim'),
])
def test_snippet_source_classification(env, tmp_path, monkeypatch, website, source_url, evidence_url, status):
    _, db, run, csv_path = env
    monkeypatch.setattr(stages, '_portals', lambda: frozenset({'portal.example'}))
    write_branches(csv_path, {'name': BRANCH, 'website': website, 'source_url': source_url})
    path = tmp_path / 'snippets.jsonl'
    write_snippets(path, snippet(source_url=evidence_url))
    assert run(snippets_path=path)[1] == 'ok'
    (fact,) = hours_facts(db)
    assert fact['status'] == status
    assert fact['source_type'] == ('own_site' if status == 'fact' else 'third_party')


@pytest.mark.parametrize('host', [
    'feverup.com', 'hotelincn.com', 'ticket.interpark.com', 'tripadvisor.co.kr',
    'kkday.com', 'yeogi.com', 'kko.to', 'wemakeprice.com', 'tmon.co.kr',
    'veltra.com', 'www.booking.com', 'kr.agoda.com', 'klook.com', 'kr.trip.com', 'booking.naver.com',
])
def test_marketplace_website_never_grants_ownership(env, tmp_path, host):
    _, db, run, csv_path = env
    url = f'https://{host}/sauna'
    write_branches(csv_path, {'name': BRANCH, 'website': url})
    path = tmp_path / 'snippets.jsonl'
    write_snippets(path, snippet(source_url=url))
    assert run(snippets_path=path)[1] == 'ok'
    if host == 'booking.naver.com':
        assert db.execute("SELECT verdict_reason FROM candidates WHERE field='snippet'").fetchone()[0] == 'denied_source'
        assert not hours_facts(db)
    else:
        (fact,) = hours_facts(db)
        assert (fact['source_type'], fact['status']) == ('third_party', 'source_claim')


@pytest.mark.parametrize('property_path, source_type', [
    ('seoul-grand-hyatt-example/fitness', 'own_site'),
    ('seoul-grand-hyatt-example-annex/fitness', 'third_party'),
    ('other-property/fitness', 'third_party'),
])
def test_property_path_is_required_even_when_only_one_branch_uses_the_host(env, tmp_path, property_path, source_type):
    _, db, run, csv_path = env
    root = 'https://www.hyatt.com/en-US/hotel/south-korea/'
    write_branches(csv_path, {'name': BRANCH, 'website': root + 'seoul-grand-hyatt-example'})
    path = tmp_path / 'snippets.jsonl'
    write_snippets(path, snippet(source_url=root + property_path))
    assert run(snippets_path=path)[1] == 'ok'
    (fact,) = hours_facts(db)
    assert fact['source_type'] == source_type


@pytest.mark.parametrize('branch, evidence_url, source_type', [
    ('Stay Omyo', 'https://www.harpersbazaar.co.kr/article/example', 'third_party'),
    ('Grand Josun Jeju', 'https://gjb.josunhotel.com/sauna', 'third_party'),
    ('Signiel Busan', 'https://LOTTEHOTEL.COM/busan-signiel', 'own_site'),
    ('Signiel Busan', 'https://lottehotel.com/busan-signiel/en/facilities/sauna', 'own_site'),
    ('Signiel Busan', 'https://lottehotel.com/busan-signiel-other/sauna', 'third_party'),
    ('Lotte Hotel Jeju', 'https://lottehotel.com/busan-signiel', None),
    ('Stay Omyo', 'https://lottehotel.com/busan-signiel', None),
])
def test_hostname_and_shared_branch_path_determine_ownership(env, tmp_path, branch, evidence_url, source_type):
    active, db, run, csv_path = env
    write_branches(csv_path,
                   {'name': 'Stay Omyo', 'source_url': 'https://www.harpersbazaar.co.kr/article/example'},
                   {'name': 'Grand Josun Jeju', 'website': 'https://gjj.josunhotel.com'},
                   {'name': 'Signiel Busan', 'website': 'https://www.lottehotel.com/busan-signiel/ko'})
    active.venue('lotte-jeju', 'Lotte Hotel Jeju', 'https://lottehotel.com/jeju-hotel/ko')
    path = tmp_path / 'snippets.jsonl'
    write_snippets(path, snippet(branch=branch, source_url=evidence_url))
    assert run(snippets_path=path)[1] == 'ok'
    if source_type is None:
        assert not hours_facts(db)
        assert tuple(db.execute("SELECT verdict, verdict_reason FROM candidates WHERE field='snippet'").fetchone()) == (
            'rejected', 'other_branch_page')
        return
    (fact,) = hours_facts(db)
    assert fact['source_type'] == source_type
    assert fact['status'] == ('fact' if source_type == 'own_site' else 'source_claim')


@pytest.mark.parametrize('origin', ['csv', 'active', 'both'])
def test_duplicate_branch_names_are_rejected(env, tmp_path, origin):
    active, db, run, csv_path = env
    if origin == 'csv':
        row = {'name': BRANCH, 'website': URL}
        write_branches(csv_path, row, row)
    elif origin == 'active':
        active.venue('first', BRANCH, URL)
        active.venue('second', BRANCH, 'https://other.example/sauna')
    else:
        write_branches(csv_path, {'name': BRANCH, 'website': URL})
        active.venue('second', BRANCH, URL + '-annex')
    path = tmp_path / 'snippets.jsonl'
    write_snippets(path, snippet())
    assert run(snippets_path=path)[1] == 'ok'
    (candidate,) = db.execute("SELECT verdict, verdict_reason FROM candidates WHERE field='snippet'").fetchall()
    assert tuple(candidate) == ('rejected', 'ambiguous_branch')
    assert not hours_facts(db)


def test_matching_csv_and_active_websites_keep_the_csv_branch(env, tmp_path):
    active, db, run, csv_path = env
    write_branches(csv_path, {'name': BRANCH, 'website': URL})
    active.venue('alpha', BRANCH, 'http://www.hotel-alpha.example/sauna/')
    path = tmp_path / 'snippets.jsonl'
    write_snippets(path, snippet())
    assert run(snippets_path=path)[1] == 'ok'
    assert tuple(db.execute("SELECT verdict, subject_ref FROM candidates WHERE field='hours'").fetchone()) == (
        'accepted', 'csv:' + BRANCH)


@pytest.mark.parametrize('personal_text', [
    '-'.join(('010', '0000', '0000')),
    '-'.join(('010', '0000', '0000')) + '으로',
    '-'.join(('02', '000', '0000')) + '에',
    '@'.join(('fixture', 'example.invalid')),
    'hanset@soulbound.co.kr',
    '담당자: 홍길동',
    'Reference: %48ANSET',
])
def test_pii_in_quote_rejects_the_entire_line(env, tmp_path, personal_text):
    _, db, run, csv_path = env
    write_branches(csv_path, {'name': BRANCH, 'website': URL})
    path = tmp_path / 'snippets.jsonl'
    write_snippets(path, snippet(f'Sauna 07:00-21:00 {personal_text}'), snippet())
    assert run(snippets_path=path)[1] == 'ok'
    (rejected,) = db.execute("SELECT verdict_reason, quote, value_json FROM candidates WHERE verdict='rejected'").fetchall()
    assert tuple(rejected) == ('pii_rejected', None, None)
    (fact,) = hours_facts(db)
    assert fact['quote'] == snippet()['quote']


@pytest.mark.parametrize('overrides, reason', [
    ({'quote': 'Admission ₩15,000 or ₩20,000'}, 'ambiguous_or_unverified_label'),
    ({'branch': 'Different Branch'}, 'unknown_branch'),
    ({'branch': 'RUNPORT'}, 'unknown_branch'),
    ({'branch': 'Excluded Spa'}, 'unknown_branch'),
    ({'source_url': 'https://www.instagram.com/sauna/'}, 'denied_source'),
    ({'source_url': 'https://blog.naver.com/sauna/'}, 'denied_source'),
    ({'source_url': 'https://www.yna.co.kr/sauna/'}, 'denied_source'),
    ({'source_url': ''}, 'no_source_url'),
    ({'source_url': 'https://[invalid'}, 'no_source_url'),
    ({'quote': ' '}, 'no_quote'),
    ({'quote': 'Sauna 06:00-22:00 ' + 'x' * 224}, 'quote_too_long'),
    ({'checked_at': '2026-02-30'}, 'invalid_checked_at'),
    ({'page_sha256': ''}, 'invalid_page_sha256'),
    ({'negative': {'field': 'hours'}}, 'unsupported_negative'),
])
def test_snippet_rejections(env, tmp_path, overrides, reason):
    _, db, run, csv_path = env
    write_branches(csv_path, {'name': BRANCH, 'website': 'https://hotel-alpha.example'},
                   {'name': 'RUNPORT'}, {'name': 'Excluded Spa', 'verification_status': 'excluded'})
    path = tmp_path / 'snippets.jsonl'
    write_snippets(path, snippet(**overrides))
    assert run(snippets_path=path)[1] == 'ok'
    candidates = db.execute("SELECT label, verdict, verdict_reason FROM candidates JOIN work_items USING(item_id) WHERE origin='official_snippet'").fetchall()
    assert candidates and {tuple(row) for row in candidates} == {('unverified', 'rejected', reason)}
    assert not db.execute("SELECT 1 FROM facts WHERE attribute IN ('open_hours','amount') AND value_json IS NOT NULL").fetchone()


@pytest.mark.parametrize('change, reason', [
    ({'negative': {'field': 'bath_presence'}}, 'unsupported_negative'),
    ({'page_sha256': ''}, 'invalid_page_sha256'),
    ({'quote': '냉탕은 제공하지 않습니다'}, None),
])
def test_run_withdraws_invalidated_bath_presence(env, tmp_path, change, reason):
    _, db, run, csv_path = env
    write_branches(csv_path, {'name': BRANCH, 'website': URL})
    path = tmp_path / 'snippets.jsonl'
    evidence = snippet('냉탕 제공')
    write_snippets(path, evidence)
    assert run(snippets_path=path)[1] == 'ok'
    presence = """SELECT f.* FROM facts f JOIN entities e USING(entity_id)
                  WHERE attribute='exists' AND kind='cold_plunge' AND status='fact'"""
    (original,) = db.execute(presence).fetchall()
    assert json.loads(original['value_json']) is True

    write_snippets(path, {**evidence, **change})
    clock = FakeClock(datetime.fromisoformat('2026-10-22T12:00:00+09:00'))
    assert run(snippets_path=path, clock=clock)[1] == 'ok'
    (closed,) = db.execute(presence).fetchall()
    assert (closed['fact_id'], closed['effective_to'], closed['closed_reason']) == (
        original['fact_id'], '2026-10-22T12:00:00+09:00', 'evidence_removed')
    assert db.execute("SELECT 1 FROM facts WHERE entity_id=? AND attribute='exists' AND status='unverified' AND effective_to IS NULL",
                      (closed['entity_id'],)).fetchone()
    if reason:
        assert db.execute("SELECT verdict_reason FROM candidates WHERE field='snippet'").fetchone()[0] == reason


def test_run_refreshes_checked_at_and_locator_in_the_existing_period(env, tmp_path):
    _, db, run, csv_path = env
    write_branches(csv_path, {'name': BRANCH, 'website': URL})
    path = tmp_path / 'snippets.jsonl'
    evidence = snippet()
    write_snippets(path, evidence)
    assert run(snippets_path=path)[1] == 'ok'
    (original,) = hours_facts(db)

    evidence.update(checked_at='2026-10-21')
    write_snippets(path, evidence)
    assert run(snippets_path=path)[1] == 'ok'
    (confirmed,) = hours_facts(db)
    assert (confirmed['fact_id'], confirmed['effective_from'], confirmed['collected_at'], confirmed['effective_to']) == (
        original['fact_id'], original['effective_from'], original['collected_at'], None)
    assert confirmed['last_confirmed_at'] == '2026-10-21T00:00:00+09:00'
    assert json.loads(confirmed['evidence_locator'])['checked_at'] == evidence['checked_at']
    assert tuple(db.execute("SELECT observed_at, origin_ref FROM candidates WHERE field='hours'").fetchone()) == (
        confirmed['last_confirmed_at'], confirmed['origin_ref'])


def test_reextract_replaces_and_withdraws_snippet_evidence(env, tmp_path):
    _, db, run, csv_path = env
    write_branches(csv_path, {'name': BRANCH, 'website': URL, 'source_url': URL, 'notes': 'Sauna 06:00-22:00'})
    path = tmp_path / 'snippets.jsonl'
    evidence = snippet()
    age = snippet('Sauna admission age 16+')
    write_snippets(path, evidence, age)
    assert run(snippets_path=path)[1] == 'ok'
    ctx = stages.Ctx(db, None, csv_path=csv_path, snippets_path=path, run_id='reextract')
    initial = db.execute("SELECT item_id FROM work_items WHERE origin='official_snippet'").fetchone()[0]
    original = next(row for row in hours_facts(db) if row['status'] == 'fact')

    evidence.update(checked_at='2026-10-21')
    write_snippets(path, evidence, age)
    stages.reextract(ctx)
    assert [r[0] for r in db.execute("SELECT item_id FROM work_items WHERE origin='official_snippet'")] == [initial]
    revised = next(row for row in hours_facts(db) if row['status'] == 'fact' and row['effective_to'] is None)
    assert revised['fact_id'] == original['fact_id']
    assert revised['collected_at'] == original['collected_at']
    assert revised['last_confirmed_at'] == '2026-10-21T00:00:00+09:00'
    assert json.loads(revised['evidence_locator'])['checked_at'] == '2026-10-21'

    write_snippets(path, snippet('Sauna 07:00-21:00'), age)
    stages.reextract(ctx)
    assert db.execute('SELECT closed_reason FROM facts WHERE fact_id=?', (revised['fact_id'],)).fetchone()[0] == 'evidence_removed'
    assert {json.loads(row['value_json']) for row in hours_facts(db) if row['effective_to'] is None} == {'06:00-22:00', '07:00-21:00'}

    path.unlink()
    stages.reextract(ctx)
    (remaining,) = [row for row in hours_facts(db) if row['effective_to'] is None]
    assert remaining['source_type'] == 'verified_csv'
    assert {row['closed_reason'] for row in hours_facts(db) if row['status'] == 'fact'} == {'evidence_removed'}


def test_run_replacement_closes_slots_missing_from_new_quote(env, tmp_path, monkeypatch):
    _, db, run, csv_path = env
    write_branches(csv_path, {'name': BRANCH, 'website': URL, 'source_url': URL, 'notes': 'Sauna 06:00-22:00'})
    path = tmp_path / 'snippets.jsonl'
    write_snippets(path, snippet(), snippet('Sauna admission age 16+'))
    assert run(snippets_path=path)[1] == 'ok'
    initial = {r['attribute']: r['fact_id'] for r in db.execute("SELECT * FROM facts WHERE status='fact'")}
    assert set(initial) == {'open_hours', 'min_age'}

    write_snippets(path, snippet('Sauna 07:00-21:00', checked_at='2026-10-21'))
    apply = stages.onto.apply_snapshot
    withdrawals = 0

    def fail_on_first_replacement(db, entity_id, attribute, source_url, values, **kwargs):
        nonlocal withdrawals
        if kwargs.get('snippet_id') and attribute == 'open_hours' and not values:
            assert db.execute('SELECT effective_to FROM facts WHERE fact_id=?', (initial['open_hours'],)).fetchone()[0] is None
            withdrawals += 1
            result = apply(db, entity_id, attribute, source_url, values, **kwargs)
            if withdrawals == 1:
                raise RuntimeError('retry replacement after closing an old snippet slot')
            return result
        return apply(db, entity_id, attribute, source_url, values, **kwargs)

    monkeypatch.setattr(stages.onto, 'apply_snapshot', fail_on_first_replacement)
    assert run(snippets_path=path)[1] == 'ok'
    assert withdrawals == 2
    assert {tuple(row) for row in db.execute('SELECT old_fact_id, new_fact_id, kind FROM corrections')
            if row['old_fact_id'] in initial.values()} == {
                (fid, None, 'evidence_removed') for fid in initial.values()}
    assert {(row['source_type'], json.loads(row['value_json'])) for row in hours_facts(db) if row['effective_to'] is None} == {
        ('verified_csv', '06:00-22:00'), ('own_site', '07:00-21:00')}
    old, replacement = [row for row in hours_facts(db) if row['source_type'] == 'own_site']
    assert old['effective_to'] == replacement['effective_from'] == '2026-10-21T00:00:00+09:00'
    (age,) = db.execute("SELECT status FROM facts WHERE attribute='min_age' AND effective_to IS NULL").fetchall()
    assert age['status'] == 'unverified'


def test_replacement_cannot_backdate_into_a_closed_period(env, tmp_path):
    _, db, run, csv_path = env
    write_branches(csv_path, {'name': BRANCH, 'website': URL})
    path = tmp_path / 'snippets.jsonl'
    clock = FakeClock(datetime.fromisoformat('2026-10-22T12:00:00+09:00'))
    write_snippets(path, snippet())
    assert run(snippets_path=path, clock=clock)[1] == 'ok'
    write_snippets(path)
    assert run(snippets_path=path, clock=clock)[1] == 'ok'
    write_snippets(path, snippet('Sauna 07:00-21:00', checked_at='2026-10-21'))
    clock.sleep(3600)
    assert run(snippets_path=path, clock=clock)[1] == 'ok'
    old, replacement = hours_facts(db)
    assert old['effective_to'] == replacement['effective_from'] == '2026-10-22T12:00:00+09:00'


@pytest.mark.parametrize('command', ['run', 'reextract'])
def test_cli_removal_restores_placeholder(tmp_path, capsys, command):
    csv_path = tmp_path / 'saunas.csv'
    write_branches(csv_path, {'name': BRANCH, 'website': URL})
    path = tmp_path / 'snippets.jsonl'
    write_snippets(path, snippet())
    twin_dir = tmp_path / 'twin'
    options = ['--csv', str(csv_path), '--snippets', str(path), '--twin-dir', str(twin_dir),
               '--active-db', str(tmp_path / 'missing.sqlite3')]
    assert main(['run', *options]) == 0
    assert json.loads(capsys.readouterr().out)['state'] == 'ok'
    path.unlink()
    assert main([command, *options]) == 0
    db = store.connect(twin_dir / 'twin.sqlite3')
    (closed,) = hours_facts(db)
    assert closed['closed_reason'] == 'evidence_removed' and closed['effective_to']
    assert db.execute("SELECT 1 FROM facts WHERE attribute='open_hours' AND status='unverified' AND effective_to IS NULL").fetchone()

    if command == 'run':
        write_snippets(path, snippet())
        assert main(['run', *options]) == 0
        old, restored = hours_facts(db)
        assert old['fact_id'] == closed['fact_id'] and restored['effective_to'] is None
        assert restored['effective_from'] >= old['effective_to']


def test_migration_preserves_work_items_and_dependent_candidates(tmp_path):
    path = tmp_path / 'twin.sqlite3'
    migration = Path(store.__file__).with_name('migrations') / '0001_twin.sql'
    at = CHECKED + 'T00:00:00+09:00'
    items = [('raw', 'active_store', URL, URL, at, 'hash', 1, 1, at),
             ('csv:item', 'verified_csv', 'csv:saunas.csv#Sauna Alpha', URL, at, 'hash', None, 2, at)]
    with sqlite3.connect(path) as old:
        old.executescript('CREATE TABLE schema_version(version TEXT PRIMARY KEY, applied_at TEXT);\n'
                          + migration.read_text())
        old.execute('INSERT INTO schema_version VALUES (?,?)', (migration.name, at))
        old.executemany('INSERT INTO work_items VALUES (?,?,?,?,?,?,?,?,?)', items)
        old.execute('INSERT INTO candidates(cand_id,item_id,seq,subject_ref,field,origin_ref,observed_at) VALUES (?,?,?,?,?,?,?)',
                    ('candidate', 'raw', 1, 'active:alpha', 'hours', 'obs', at))

    db = store.connect(path)
    assert [tuple(row) for row in db.execute('SELECT * FROM work_items ORDER BY seq')] == items
    assert tuple(db.execute('SELECT cand_id, item_id FROM candidates').fetchone()) == ('candidate', 'raw')
    assert not db.execute('PRAGMA foreign_key_check').fetchall()
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("DELETE FROM work_items WHERE item_id='raw'")
    db.execute('INSERT INTO work_items VALUES (?,?,?,?,?,?,?,?,?)',
               ('snippet', 'official_snippet', URL, URL, at, 'hash', None, 3, at))
    assert store.connect(path).execute('SELECT count(*) FROM work_items').fetchone()[0] == 3


def test_combined_cold_warm_bath_words_name_both_baths():
    from hanset_active.extract import fields
    for text in ('남녀 사우나에는 냉온탕, 습식·건식 사우나가 갖춰져 있어', '건식 사우나와 냉·온탕에서'):
        baths = [r['value'] for r in fields.extract(text) if r['field'] == 'bath_composition']
        assert baths and {'냉탕', '온탕'} <= set(baths[0])
