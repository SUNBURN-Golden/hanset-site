"""Offline Twin prices and historical review reconciliation."""
import json

import pytest

from hanset_active.extract.validation import ACTIVE_VALIDATION_VERSION
from hanset_twin import prices, stages
from hanset_twin.cli import main
from tests.twin.test_official_snippets import BRANCH, URL, snippet, write_branches, write_snippets
from tests.twin.test_twin import env  # noqa: F401

PRICE = 'price_day_pass'
OPEN = "SELECT * FROM review_queue WHERE kind='ambiguous_extraction' AND state='open'"


def price(amount, **quals):
    return {'amount': amount, 'ticket': 'day_pass', 'scope': 'unspecified', **quals}


@pytest.mark.parametrize('amount, text, reason', [
    (3000, '어린이 수건 대여 3,000원', 'rental'),
    (5000, '락커 5,000원', 'rental'),
    (3000, '수건 대여 가능 3,000원', 'rental'),
    (9000, '가운 대여 9,000원', 'rental'),
    (3000, 'Towel rental KRW 3,000', 'rental'),
    (600, '주차 요금 600원', 'parking'),
    (3600, '이용시간 연장 3,600원', 'extension'),
    (3600, '입장료 시간당 3,600원', 'time_rate'),
    (3600, 'KRW 3,600 per 1 hour', 'time_rate'),
    (600, '30분마다 600원', 'time_rate'),
    (600, '600원 / 30 min', 'time_rate'),
    (3000, '추가 요금 3,000원', 'add_on'),
    (7000, '소인 전용 입장권 7,000원', 'child_only'),
    (7000, '어린이만 이용 가능 7,000원', 'child_only'),
    (7000, 'Child-only pass KRW 7,000', 'child_only'),
    (7000, 'Children only KRW 7,000', 'child_only'),
    (45000, '1 person 60 min ₩45,000', 'short_duration'),
])
def test_non_admission(amount, text, reason):
    assert prices.classify_day_pass(price(amount), text).reason == 'day_pass_' + reason
    assert stages.classify_price_note(text, amount)[0] != 'day_pass'


@pytest.mark.parametrize('text, quals', [
    ('어린이 입장료 8,000원', {'audience': 'child'}),
    ('어린이 요금 8,000원', {'audience': 'child'}),
    ('평일 소인 입장 8,000원', {'audience': 'child', 'scope': 'weekday'}),
    ('Weekend child admission KRW 8,000', {'audience': 'child', 'scope': 'weekend'}),
    ('어린이 1시간 입장권 8,000원', {'audience': 'child', 'duration_hours': 1}),
    ('주말 성인 입장 8,000원', {'audience': 'adult', 'scope': 'weekend'}),
    ('2시간 8,000원', {'duration_hours': 2}),
    ('90분 이용권 8,000원', {'duration_hours': 1.5}),
])
def test_admission(text, quals):
    assert prices.classify_day_pass(price(8000), text) == prices.Decision(
        price(8000, **quals), clear_tier='입장' in text or 'admission' in text)


@pytest.mark.parametrize('suffix', ['수건 제공', '락커 포함', '주차 가능', '가운 무료', 'free parking',
                                    'towels provided', 'locker available', '12세 초과', '가운데'])
def test_amenity_is_not_a_charge(suffix):
    note = f'평일 입장 600원 ({suffix})'
    assert stages.classify_price_note(note, 600) == ('day_pass', {'scope': 'weekday'})
    assert prices.classify_day_pass(price(600), note).reason is None


@pytest.mark.parametrize('text', ['예정 15k', 'maybe 15000', '확인 중 1만5천원', '15 000 / 18 000',
                                  '평일·주말 입장 15,000원', '성인·어린이 입장 15,000원',
                                  '평일 입장 15,000원 / 주말 입장 15,000원'])
def test_uncertain(text):
    assert prices.classify_day_pass(price(15000), text).ambiguous


def test_conflict_and_other_tickets():
    for quals in [dict(scope='weekend'), dict(audience='adult'), dict(duration_hours=3)]:
        assert prices.classify_day_pass(price(8000, **quals), '평일 어린이 2시간 입장 8,000원').ambiguous
    for ticket in ['drop_in', 'guest_rate', 'listed_price']:
        value = price(8000, ticket=ticket)
        assert prices.classify_day_pass(value, '시간당 8,000원') == prices.Decision(value)
    assert stages.classify_price_note('어린이 간식 8,000원', 8000) == ('listed_price', {})


def active_run(env, observations, source='own_site', structured=False):
    active, db, run, csv = env
    active.venue('sample', BRANCH, URL)
    active.doc(URL, '2026-10-01T09:00:00+09:00', observations, 'sample', source)
    if structured:
        validation = dict(version=ACTIVE_VALIDATION_VERSION, reason=None, evidence_hash='a' * 64,
                          policy_version=stages.POLICY_VERSION, document_kind='venue', country_status='domestic',
                          attribution_status='single_branch', branch_key_hash=stages.deterministic_id('branch', 'sample'))
        active.db.execute('UPDATE raw_documents SET blob_path=NULL')
        active.db.execute("UPDATE observations SET quote='', locator=?", (json.dumps({'validation': validation}),))
        active.db.commit()
    assert run()[1] == 'ok'
    return stages.Ctx(db, active.db, csv_path=csv, snippets_path=csv.with_name('snippets.jsonl'), run_id='test')


def test_shared_review_veto(env, monkeypatch):
    monkeypatch.setattr(stages, 'excluded_host', lambda host, **kw: host == 'hotel-alpha.example')
    db = active_run(env, [
        (PRICE, price(9000), 'source_claim', '요금 9,000원 / 11,000원'),
        ('hours', {'hours': '06:00-22:00'}, 'unverified', '운영시간 06:00-22:00'),
        (PRICE, price(3000), 'source_claim', '평일 입장 3,000원'),
    ], 'third_party').db
    assert not db.execute(OPEN).fetchall()
    assert db.execute("SELECT count(*) FROM candidates WHERE verdict_reason='ambiguous_or_unverified_label'").fetchone()[0] == 2
    assert db.execute("SELECT status FROM facts WHERE attribute='amount' AND value_json='3000'").fetchone()[0] == 'source_claim'


@pytest.mark.parametrize('source,label', [('own_site', 'fact'), ('third_party', 'source_claim')])
@pytest.mark.parametrize('quote', ['평일·주말 입장 9,000원', '요금 9,000원 / 11,000원', 'maybe 9k'])
def test_unclear_observation(env, source, label, quote):
    db = active_run(env, [(PRICE, price(9000), label, quote)], source).db
    assert len(db.execute(OPEN).fetchall()) == 1
    assert db.execute('SELECT label FROM candidates').fetchone()[0] == 'unverified'


def test_structured_validation(env):
    ctx = active_run(env, [(PRICE, price(3000, duration_hours=1), 'fact', ''),
                           (PRICE, price(8000, audience='child'), 'unverified', '')], structured=True)
    assert len(ctx.db.execute(OPEN).fetchall()) == 1
    reasons = ctx.db.execute('SELECT verdict_reason FROM candidates WHERE quote IS NULL')
    assert {reason for reason, in reasons} == {'day_pass_short_duration', 'ambiguous_or_unverified_label'}
    ctx.active.execute("UPDATE observations SET locator='{}'")
    stages.reextract(ctx)
    assert ctx.db.execute("SELECT count(*) FROM candidates WHERE verdict_reason='validation_missing'").fetchone()[0] == 2


def snippet_run(env, *quotes, **row):
    _, db, run, csv = env
    write_branches(csv, dict(name=BRANCH, website=URL, source_url=URL, **row))
    path = csv.with_name('snippets.jsonl')
    write_snippets(path, *(snippet(q) for q in quotes))
    assert run(snippets_path=path)[1] == 'ok'
    return stages.Ctx(db, None, csv_path=csv, snippets_path=path, run_id='test')


def test_child_csv_and_official(env):
    ctx = snippet_run(env, '어린이 입장료 8,000원 (수건 포함)', price_krw='7000', price_note='평일 소인 입장 7,000원')
    rows = ctx.db.execute("SELECT source_type,value_json FROM candidates WHERE field=? AND verdict='accepted'", (PRICE,))
    assert {s: json.loads(v) for s, v in rows} == {
        'verified_csv': price(7000, audience='child', scope='weekday'), 'own_site': price(8000, audience='child')}
    assert dict(ctx.db.execute("SELECT value_json,status FROM facts WHERE attribute='amount' AND value_json IS NOT NULL")) == {
        '7000': 'source_claim', '8000': 'fact'}


@pytest.mark.parametrize('quote', ['평일 성인 입장료 15,000원 / 주말 어린이 입장료 8,000원',
                                   '평일 성인 입장 15,000원 / 주말 어린이 입장 8,000원'])
def test_local_tiers(env, quote):
    db = snippet_run(env, quote).db
    rows = db.execute("SELECT value_json FROM candidates WHERE field=? AND verdict='accepted' ORDER BY value_json", (PRICE,))
    assert [json.loads(v) for v, in rows] == [price(15000, scope='weekday', audience='adult'),
                                             price(8000, scope='weekend', audience='child')]


@pytest.mark.parametrize('extra,reason', [('수건 대여', 'rental'), ('30분마다', 'time_rate'), ('어린이 전용', 'child_only')])
def test_separate_charge(env, extra, reason):
    db = snippet_run(env, f'평일 입장 15,000원 / {extra} 600원').db
    assert dict(db.execute("SELECT json_extract(value_json,'$.amount'),verdict_reason FROM candidates WHERE field=?",
                           (PRICE,))) == {15000: None, 600: 'day_pass_' + reason}
    assert not db.execute(OPEN).fetchone()


def test_same_tier_conflict(env):
    db = snippet_run(env, '평일 입장 15,000원', '평일 입장 18,000원').db
    assert len(db.execute(OPEN).fetchall()) == 2


def test_reextract_review_identity_and_rollback(env, monkeypatch):
    with monkeypatch.context() as old:
        old.setattr(prices, 'classify_day_pass', lambda v, q: prices.Decision(v, ambiguous=True))
        ctx = active_run(env, [
            (PRICE, price(8000), 'fact', '어린이 입장료 8,000원'),
            (PRICE, price(3000), 'fact', '수건 대여 3,000원'),
            (PRICE, price(9000), 'source_claim', '평일 입장 9,000원 예정'),
        ])
    db = ctx.db
    before = {json.loads(r['details'])['value']['amount']: r for r in db.execute(OPEN)}
    assert len(before) == 3
    monkeypatch.setattr(stages, 'excluded_host', lambda host, **kw: host == 'shared.example')
    for key, url in [('shared', 'https://SHARED.example./'), ('missing', None), ('orphan', URL),
                     ('bad', 'https://shared.example:bad'), ('invalid', 'https://[shared.example')]:
        db.execute("INSERT INTO review_queue VALUES (?,'ambiguous_extraction','gone',?,'open','then')",
                   (key, json.dumps({'field': 'hours', 'source_url': url})))

    def queue():
        return db.execute('SELECT * FROM review_queue ORDER BY review_id').fetchall()

    original = queue()
    with monkeypatch.context() as fail:
        def abort(*args):
            raise RuntimeError('forced failure')
        fail.setattr(stages, 'quality_check', abort)
        with pytest.raises(RuntimeError, match='forced failure'):
            stages.reextract(ctx)
    assert queue() == original
    stats = stages.reextract(ctx)['ambiguous_reviews']
    assert stats == {'before_by_field': {PRICE: 3, 'hours': 5}, 'after_by_field': {PRICE: 1, 'hours': 4},
                     'resolved_by_reason': {'non_official_source': 1, 'day_pass_scope_resolved': 1, 'day_pass_rental': 1}}
    after = {r['review_id']: r for r in queue()}
    for amount, reason in [(8000, 'day_pass_scope_resolved'), (3000, 'day_pass_rental'), (9000, None)]:
        old = before[amount]
        current = after[old['review_id']]
        details = json.loads(current['details'])
        assert details.get('resolution_reason') == reason
        if amount != 3000:
            assert current['ref'] != old['ref']
            assert details['original_value'] == price(amount)
    assert json.loads(after[before[8000]['review_id']]['details'])['value']['audience'] == 'child'
    assert stages.reextract(ctx)['ambiguous_reviews']['resolved_by_reason'] == {}
    assert queue() == list(after.values())


def test_reextract_cli_closes_old_charge_once(env, monkeypatch, capsys):
    with monkeypatch.context() as old:
        old.setattr(prices, 'classify_day_pass', lambda v, q: prices.Decision(v))
        ctx = active_run(env, [(PRICE, price(5000), 'fact', '락커 대여 5,000원')])
    query = "SELECT effective_from,effective_to FROM facts WHERE attribute='amount' AND value_json='5000'"
    assert ctx.db.execute(query).fetchone()[1] is None
    ctx.snippets_path.touch()
    periods = []
    for _ in range(2):
        assert main(['reextract', '--twin-dir', str(ctx.csv_path.parent / 'twin'),
                     '--active-db', str(env[0].path), '--csv', str(ctx.csv_path),
                     '--snippets', str(ctx.snippets_path)]) == 0
        stats = json.loads(capsys.readouterr().out)
        assert stats['origins']['active_store'] == {'items': 1, 'candidates': 1}
        assert stats['active_rejections'] == {'day_pass_rental': 1}
        periods.append(ctx.db.execute(query).fetchall())
    assert periods[0] == periods[1] and periods[0][0][1]
    assert ctx.db.execute("SELECT 1 FROM corrections WHERE kind='evidence_removed'").fetchone()


def test_sentence_wide_labels_do_not_leak_between_prices():
    quote = '주중 입장 1만5천원 / 주말 입장 18,000원 / 1시간당 600원'
    for amount, scope in [(15000, 'weekday'), (18000, 'weekend')]:
        value = price(amount, scope='weekend', duration_hours=1)
        decision = prices.classify_day_pass(value, quote)
        assert decision == prices.Decision(price(amount, scope=scope), clear_tier=True)
    assert prices.classify_day_pass(price(600), quote).reason == 'day_pass_time_rate'


def test_admission_tariff_table(env):
    table = '성인 입장료 15,000원 / 어린이 요금 8,000원'
    assert stages.classify_price_note(table, 8000) == ('day_pass', {'audience': 'child'})
    assert stages.classify_price_note(table.replace('요금', '간식'), 8000) == ('listed_price', {})
    db = snippet_run(env, table).db
    rows = db.execute("SELECT value_json FROM candidates WHERE field=? AND verdict='accepted'", (PRICE,))
    assert {json.loads(v)['audience'] for v, in rows} == {'adult', 'child'}


def test_active_normalization_preserves_relevance_failure(env):
    ctx = active_run(env, [(PRICE, price(8000), 'fact', '주말 어린이 입장 8,000원')])
    ctx.active.execute("UPDATE observations SET quote='평일 어린이 입장 8,000원'")
    stages.reextract(ctx)
    candidate = ctx.db.execute('SELECT * FROM candidates WHERE field=?', (PRICE,)).fetchone()
    assert json.loads(candidate['value_json']) == price(8000, scope='weekday', audience='child')
    assert candidate['verdict_reason'] == 'quote_not_in_main_text'
    assert not ctx.db.execute(OPEN).fetchall()
