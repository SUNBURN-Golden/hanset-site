"""Backfill of Q1 evidence fields from already-stored observation quotes. All synthetic."""
import json
import pytest
from hanset_active.venues import upsert_venue
from hanset_active.labeling import store_observation
from hanset_active.extract.fields import extract
from hanset_active.reextract_fields import reextract_fields


@pytest.fixture
def venue(bot):
    vid = upsert_venue(bot.db, 'Reextract Spa', website='https://spa.example.com')
    return bot.db.execute('SELECT venue_key FROM venues WHERE venue_id=?', (vid,)).fetchone()[0]


def _seed(bot, venue_key, field, quote, url):
    row = next(r for r in extract(quote) if r['field'] == field)
    return store_observation(bot.db, venue_key, row, source_url=url, source_type='own_site', clock=bot.clock)


def _rapid(bot, venue_key):
    return bot.db.execute(
        "SELECT * FROM observations WHERE venue_key=? AND field='rapid_cold_plunge'", (venue_key,)).fetchall()


def test_reextract_backfills_rapid_fact_from_bath_composition(bot, venue):
    _seed(bot, venue, 'bath_composition', '급냉탕, 냉탕, 온탕', 'https://spa.example.com/bath')
    result = reextract_fields(bot.db, apply=True, clock=bot.clock)
    assert result['state'] == 'applied'
    assert result['added']['rapid_cold_plunge'] >= 1
    rows = _rapid(bot, venue)
    assert rows
    assert any(r['label_status'] == 'fact' and json.loads(r['value_json']) is True for r in rows)


def test_reextract_cold_temp_candidate_is_unverified(bot, venue):
    _seed(bot, venue, 'cold_bath_temp_c', '냉탕 12℃', 'https://spa.example.com/cold')
    result = reextract_fields(bot.db, apply=True, clock=bot.clock)
    assert result['added']['rapid_cold_plunge'] >= 1
    rows = _rapid(bot, venue)
    assert any(r['label_status'] == 'unverified' and json.loads(r['value_json']) is True for r in rows)
    assert not any(r['label_status'] == 'fact' for r in rows)


def test_reextract_is_idempotent(bot, venue):
    _seed(bot, venue, 'bath_composition', '급냉탕, 냉탕, 온탕', 'https://spa.example.com/bath')
    first = reextract_fields(bot.db, apply=True, clock=bot.clock)
    second = reextract_fields(bot.db, apply=True, clock=bot.clock)
    assert first['added']['rapid_cold_plunge'] >= 1
    assert all(v == 0 for v in second['added'].values())


def test_reextract_dry_run_writes_nothing(bot, venue):
    _seed(bot, venue, 'bath_composition', '급냉탕, 냉탕, 온탕', 'https://spa.example.com/bath')
    before = bot.db.execute("SELECT count(*) FROM observations WHERE field='rapid_cold_plunge'").fetchone()[0]
    result = reextract_fields(bot.db, apply=False, clock=bot.clock)
    assert result['state'] == 'dry_run'
    assert result['after'] == result['before']
    after = bot.db.execute("SELECT count(*) FROM observations WHERE field='rapid_cold_plunge'").fetchone()[0]
    assert after == before
