"""Shared real Chromium inputs and evidence assertions for both browser channels."""
import json
from pathlib import Path

from crawler.privacy_filter import ai_payload

SHARED = [case for case in json.loads((Path(__file__).resolve().parents[1] / 'fixtures/minimal_regions.json').read_text())
          if not case.get('http_only')]
BROWSER_CASES = SHARED + [
    dict(name='computed-' + name, reason='private_region',
         html=f'<style>.outer {{{style}}}</style><div class="outer"><main style="visibility:visible">'
              'EXCLUDED_CANARY_A</main></div><article>Later</article>')
    for name, style in [('none', 'display:none'), ('hidden', 'visibility:hidden'), ('collapse', 'visibility:collapse')]
] + [
    dict(name='no-layout', reason='private_region',
         html='<style>main {display:contents}</style><main>EXCLUDED_CANARY_A</main><article>Later</article>'),
    dict(name='computed-descendants', title='', locator='main', excerpt='Public guide',
         excluded=['EXCLUDED_CANARY_A'],
         html='<style>.gone{display:none}.collapsed{visibility:collapse}.off{visibility:hidden}'
              '.on{display:inline;visibility:visible}</style><main>Public '
              '<span class="gone">EXCLUDED_CANARY_A</span><span class="collapsed">EXCLUDED_CANARY_A</span>'
              '<span class="off"><span class="on">EXCLUDED_CANARY_A</span></span>'
              '<span class="on">guide</span></main>')
]
REPLAY = next(case for case in SHARED if case['name'] == 'privacy-markers')


def check_clean(case, *values):
    serialized = json.dumps(values, ensure_ascii=False)
    for marker in case.get('excluded', []):
        assert marker not in serialized, (case['name'], marker)


def check_evidence(store, reservation, case):
    db = store.db
    rid = reservation['id']
    saved = db.execute('SELECT data FROM observations WHERE reservation_id=?', (rid,)).fetchall()
    record = json.loads(db.execute('SELECT data FROM records WHERE id=?', (reservation['record_id'],)).fetchone()[0])
    assert not db.execute('SELECT 1 FROM archives WHERE reservation_id=?', (rid,)).fetchone()
    ack = db.execute('SELECT ack FROM reservations WHERE id=?', (rid,)).fetchone()[0]
    check_clean(case, record)
    if 'reason' in case:
        assert not saved and ack is None, case['name']
        assert record['extracted_facts'] == record['evidence_locator'] == [], case['name']
        return
    assert ack and len(saved) == 1, case['name']
    observation = json.loads(saved[0][0])
    check_clean(case, observation, ai_payload(record))
    for data in (record, observation):
        assert data['title'] == case['title'], case['name']
        evidence, = data['evidence_locator']
        assert evidence['locator'] == case['locator'], case['name']
        assert ' '.join(evidence['quote'].split()) == case.get('quote', case['excerpt']), case['name']
        assert [f['value'] for f in data['extracted_facts']] == case.get('rates', []), case['name']
