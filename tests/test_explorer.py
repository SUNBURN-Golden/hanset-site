"""Explorer regressions. Node uses a DOM double; no browser is launched here."""
import datetime as dt
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'site'))
import build_site as B
from test_detail_evidence import PARK_NOVEMBER, sunday_fixture_cases, sunday_fixture_pages

ROOT = Path(__file__).resolve().parents[1]


class Elements(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.elements = []
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


class Explorer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.today = dt.date(2026, 10, 23)
        cls.enterClassContext(patch.dict(B.CLOSED_ALL, {
            'signiel-seoul': B.CLOSED_ALL['signiel-seoul'] | {'checked': '2026-10-18'},
        }))
        cls.venues, events, *_ = B.load(cls.today)
        cls.by_slug = {v['slug']: v for v in cls.venues}
        cls.site = B.Site(cls.today, True)
        B.build(cls.site, cls.venues, events, cls.today)

    def test_minimal_home_and_finder_explorer_order(self):
        home, finder = (self.site.pages[p] for p in ('/', '/finder/'))
        self.assertNotIn('<form class="filters"', home)
        self.assertNotIn('class="illrow', home)
        self.assertIn('SWEAT ON KOREA', home)
        self.assertIn('/assets/js/search.js?v=', home)
        positions = [finder.index(token) for token in (
            '<form class="filters"', 'id="f-count"', 'id="finder-list"')]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('/assets/js/finder.js?v=', finder)
        self.assertIn('id="pictures"', self.site.pages['/guide/'])
        self.assertNotIn('/ads/', self.site.pages)

    def test_advanced_filters_closed_and_basic_fields_outside_details(self):
        page = self.site.pages['/finder/']
        form = page[page.index('<form class="filters"'):page.index('</form>')]
        basic, more = form.split('<details class="more-filters">')
        self.assertIn('<summary>More filters <span id="f-more-count"></span></summary>', more)
        self.assertNotIn(' open', more.split('>')[0])
        for field in ('f-sub', 'f-sort', 'f-sunday', 'f-price', 'f-hyrox', 'f-cf', 'f-reset'):
            self.assertIn(f'id="{field}"', more)
            self.assertNotIn(f'id="{field}"', basic)
        for token in ('data-seg="city"', 'data-seg="type"', 'id="f-q"'):
            self.assertIn(token, basic)

    def test_finder_has_list_map_pins_and_sheet(self):
        page = self.site.pages['/finder/']
        self.assertIn('id="view-list"', page)
        self.assertIn('id="view-map"', page)
        self.assertIn('id="place-map"', page)
        self.assertIn('id="place-sheet"', page)
        self.assertEqual(page.count('class="place-pin"'), len(self.venues))
        self.assertEqual(page.count('data-sheet='), len(self.venues))
        self.assertIn('/assets/js/finder-map.js?v=', page)
        self.assertIn('Pins follow the published city and district.', page)
        for path, other in self.site.pages.items():
            if path == '/finder/':
                continue
            with self.subTest(path=path):
                self.assertNotIn('id="place-map"', other)
                self.assertNotIn('class="place-pin"', other)

    def test_all_regional_venues_remain_in_the_list_once(self):
        for path in ('/finder/',):
            elements = Elements(self.site.pages[path]).elements
            cards = [a for tag, a in elements if tag == 'article' and 'data-slug' in a]
            self.assertEqual(len(cards), len(self.venues))
            self.assertEqual({a['data-slug'] for a in cards}, set(self.by_slug))
            self.assertTrue(all('hidden' not in a for a in cards))
            for city in ('seoul', 'busan', 'jeju', 'gyeonggi'):
                self.assertEqual({a['data-slug'] for a in cards if a['data-city'] == city},
                                 {v['slug'] for v in self.venues if v['city_key'] == city})

    def test_city_filter_is_single_control_without_map_tabs(self):
        for path in ('/finder/',):
            page = self.site.pages[path]
            self.assertEqual(page.count('data-seg="city"'), 1)
            group = re.search(r'<div class="seg" data-seg="city".*?</div>', page)[0]
            self.assertEqual([a['data-v'] for tag, a in Elements(group).elements if tag == 'button'],
                             ['', 'seoul', 'busan', 'jeju', 'gyeonggi'])

    def test_css_keeps_map_styles_and_compacts_mobile_hero(self):
        css = (ROOT / 'site/static/css/site.css').read_text()
        self.assertIn('.place-map', css)
        self.assertIn('.place-pin', css)
        self.assertIn('.place-sheet', css)
        self.assertIn('[hidden]{display:none!important}', css)
        self.assertIn('.home-search h1{font-size:40px;', css)
        self.assertIn('.search-form input{', css)
        self.assertNotIn('.home-hero', css)

    def test_finder_and_categories_keep_ordinary_venue_order(self):
        # Stable sorting keeps the original venue order when the other keys tie.
        ranked = sorted(self.venues, key=lambda v: (not v['price'], v['status'] != 'verified', -len(v['facts'])))
        for category in ('finder', 'sauna', 'crossfit', 'hyrox', 'gym'):
            with self.subTest(category=category):
                elements = Elements(self.site.pages[f'/{category}/']).elements
                actual = [a['data-slug'] for tag, a in elements if tag == 'article' and 'data-slug' in a]
                expected = [v['slug'] for v in ranked if category == 'finder' or category in B.venue_categories(v)]
                self.assertEqual(actual, expected)

    def test_details_keep_official_links_dates_and_freshness(self):
        for v in self.venues:
            with self.subTest(venue=v['slug']):
                page = self.site.pages[f'/finder/{v["slug"]}/']
                verify = page.split('<div class="verify">', 1)[1].split('</div>', 1)[0]
                sources = verify.split('<p>Source: ', 1)[1].split('</p>', 1)[0]
                source_links = [a for tag, a in Elements(sources).elements if tag == 'a']
                self.assertEqual([a['href'] for a in source_links], [v['source'], *(url for _, url in v['extra_sources'])])

                actions = page.split('<div class="btnrow detail-actions">', 1)[1].split('</div>', 1)[0]
                official = re.findall(r'<a\b[^>]*>Official site</a>', actions)
                official_links = [a for tag, a in Elements(''.join(official)).elements if tag == 'a']
                website = v['website']
                self.assertEqual([a['href'] for a in official_links], [website] if website and 'map.naver.com' not in website else [])
                for link in source_links + official_links:
                    self.assertEqual(set(link['rel'].split()), {'noopener', 'noreferrer'})
                self.assertIn(f'Last checked {v["last_verified"]:%Y.%m.%d}', verify)
                self.assertEqual('badge-old' in verify, (self.today - v['last_verified']).days > 90)

    def test_details_keep_original_next_venue_sequence(self):
        for v in self.venues:
            with self.subTest(venue=v['slug']):
                city = [entry for entry in self.venues if entry['city_key'] == v['city_key']]
                sequence = city if len(city) > 1 else self.venues
                next_venue = sequence[(sequence.index(v) + 1) % len(sequence)]
                page = self.site.pages[f'/finder/{v["slug"]}/']
                next_link = re.findall(r'<p class="next-venue"><a href="([^"]+)"', page)
                self.assertEqual(next_link, [f'/finder/{next_venue["slug"]}/'])

    def test_prices_keep_confirmed_terms_and_withhold_operator_profile_rates(self):
        for v in self.venues:
            for key, value in v['facts']:
                if B.is_price_context(key) and value.strip() and value != B.PENDING:
                    claim = B.resolve_publication(v, key, value, self.today)
                    if claim:
                        self.assertIn(B.E(claim.value), B.price_html(v, self.today), v['slug'])
            if v['price']:
                self.assertIn(B.E(v['price']), B.price_html(v, self.today))
                if v['price_caveat']:
                    self.assertIn(B.E(v['price_caveat']), B.price_html(v, self.today))
        repo = self.by_slug['solo-sauna-repo-noryangjin']
        terms = next(value for key, value in repo['facts'] if key == 'Price')
        page = self.site.pages['/finder/solo-sauna-repo-noryangjin/']
        self.assertNotIn(B.E(terms), page)
        self.assertNotIn('₩45,000', page)
        self.assertIn('<th>Price</th><td>Not confirmed yet</td>', page)
        # List cards are headline-only (PR #62): full terms live on the venue page.
        for output in (B.venue_card(repo, self.today), B.venue_contents(repo, self.today)):
            self.assertNotIn('class="price-short"', output)
            self.assertNotIn(B.E(terms), output)

    def test_access_age_time_tattoo_and_provenance_remain_verbatim(self):
        mandatory = {'Closed', 'Booking', 'Who can use', 'Conditions', 'Age', 'Capacity', 'Session length',
                     'Time allowed', 'Entry', 'Non-guests', 'Open-air bath rules', 'Types · length'}
        for v in self.venues:
            rows = [row for _, values in B.fact_groups(v, self.today) for row in values]
            _, sunday_claims = B.route_sunday_facts(v['facts'], v['facts_ko'])
            for key, value in v['facts']:
                if value.strip() and (key.startswith('Hours') or key in mandatory):
                    remainder, _, clause = value.rpartition(' · ')
                    if (key, clause) in sunday_claims and (key, value) not in sunday_claims:
                        self.assertIn((key, remainder), rows, v['slug'])
                    else:
                        self.assertIn((key, value), rows + sunday_claims, v['slug'])
            for claim in [row for row in rows if isinstance(row, B.SundayClaim)] + sunday_claims:
                rendered = B.fact_value_html(claim, v, self.today)
                evidence = v['sunday_evidence']
                if not evidence or evidence.source_url != v['source']:
                    self.assertNotIn(f'href="{B.E(v["source"])}"', rendered)
                if not evidence or evidence.checked_on != v['last_verified']:
                    self.assertNotIn(f'Checked {B.dot(v["last_verified"])}', rendered)
            self.assertTrue(any(key == 'Tattoos' for key, _ in rows))
            if not B.FOREIGNER.get(v['slug'], {}).get('tattoo') and not any('tattoo' in val.lower() for _, val in v['facts'] + [('Tip', tip) for tip in v['tips']]):
                self.assertIn(('Tattoos', B.UNKNOWN), rows)
        grand = self.by_slug['grand-josun-busan']
        self.assertIn(B.E("Children 12 and under can't enter, for safety."), self.site.pages['/finder/grand-josun-busan/'])
        sisu = self.by_slug['sisu-house']
        for key, value in sisu['facts']:
            if key in ('Booking', 'Capacity'):
                self.assertIn(B.E(value), B.price_html(sisu, self.today) + B.venue_facts(sisu, self.today))

    def test_zest_weekday_hours_survive_and_unverified_sunday_claims_stay_pending(self):
        zest = self.by_slug['crossfit-zest']
        page = self.site.pages['/finder/crossfit-zest/']
        main_hours = next(value for key, value in zest['facts'] if key == 'Hours (main box)')
        remainder, clause = main_hours.rsplit(' · ', 1)
        self.assertNotIn(B.E(main_hours), page)
        official = B.fact_provenance(zest, remainder, self.today)
        self.assertIn(f'href="{B.E(zest["source"])}"', official)
        self.assertEqual(page.count(B.E(remainder) + official), 2)
        self.assertNotIn(B.E(clause), page)
        hannam = self.by_slug['crossfit-hannam']
        reply = next(value for key, value in hannam['facts'] if key == 'Sunday')
        hannam_page = self.site.pages['/finder/crossfit-hannam/']
        self.assertNotIn(B.E(reply), hannam_page)
        self.assertIn('<th>Sunday</th><td>Not confirmed yet</td>', hannam_page)

    def test_pending_reply_is_unlinked_and_confirmed_booking_keeps_official_provenance(self):
        grand = self.by_slug['grand-hyatt-seoul']
        zest = self.by_slug['crossfit-zest']
        cases = (
            (grand, B.FOREIGNER[grand['slug']]['restriction'], 'awaiting official hotel reply', False),
            (zest, next(value for _, value in zest['facts'] if 'after an email reply' in value),
             'after an email reply', True),
        )
        for v, value, phrase, confirmed in cases:
            with self.subTest(venue=v['slug']):
                self.assertIn(phrase, value)
                note = B.fact_provenance(v, value, self.today)
                self.assertNotIn('Venue reply', note)
                self.assertIn(f'Checked {B.dot(v["last_verified"])}', note)
                if confirmed:
                    self.assertIn('Official source', note)
                    self.assertIn(f'href="{B.E(v["source"])}"', note)
                else:
                    self.assertIn('Unconfirmed', note)
                    self.assertNotIn('Official source', note)
                    self.assertNotIn('href=', note)
                self.assertIn(B.E(value) + note, self.site.pages[f'/finder/{v["slug"]}/'])

    def test_shared_official_and_reply_citation_does_not_use_closure_date(self):
        v = self.by_slug['paradise-hotel-busan']
        value = next(value for key, value in v['facts'] if key == 'Closed')
        self.assertIn('October: 10/28 (official page and hotel reply)', value)
        detail = self.site.pages[f'/finder/{v["slug"]}/']
        self.assertNotIn(B.E(value), detail)
        self.assertIn('<th>Closed</th><td>Not confirmed yet</td>', detail)

    def test_dash_reply_provenance_for_paradise_and_sisu_facts(self):
        for slug, checked, keys in (
                ('paradise-hotel-busan', '2026-10-17', {'Guest discount rate', 'Non-guests'}),
                ('sisu-house', '2026-10-18', {'Price', 'Hours', 'Closed', 'Booking', 'Capacity'})):
            v = self.by_slug[slug]
            facts = [(key, value) for key, value in v['facts'] if key in keys]
            self.assertEqual({key for key, _ in facts}, keys)
            outputs = (self.site.pages[f'/finder/{slug}/'],)  # cards/previews headline-only (PR #62)
            for key, value in facts:
                with self.subTest(venue=slug, fact=key):
                    self.assertIn(f'— venue reply, {checked}', value)
                    if key in ('Booking', 'Capacity'):
                        note = B.fact_provenance(v, value, self.today)
                        self.assertIn(f'Venue reply · {checked} ·', note)
                        self.assertNotIn('href=', note)
                        for output in outputs:
                            self.assertIn(B.E(value) + note, output)
                    else:
                        for output in outputs:
                            self.assertIn(f'<th>{key}</th><td>Not confirmed yet</td>', output)
                            self.assertNotIn(B.E(value), output)
                            for amount in re.findall(r'₩[\d,]+', value):
                                self.assertNotIn(amount, output)

    def test_reply_dates_are_scoped_to_explicit_citations(self):
        v = self.by_slug['paradise-hotel-busan']
        cases = (
            ('Closed 10/28 (venue reply 10/19)', '10/19'),
            ('Closed 10/28 (hotel reply 2026-10-18)', '2026-10-18'),
            ('Closed 10/28 (venue reply)', 'date not confirmed'),
            ('Closed 10/28 (hotel reply)', 'date not confirmed'),
            ('Closed 10/28 — venue reply, 2026-10-18', '2026-10-18'),
            ('Closed 10/28 — hotel reply, 2026.10.18', '2026.10.18'),
            ('Closed 10/28 -- venue reply, 2026-10-17', '2026-10-17'),
            ('Closed 10/28 -- hotel reply, 10/19', '10/19'),
            ('Closed 10/28 — venue reply', 'date not confirmed'),
            ('Closed 10/28 -- hotel reply', 'date not confirmed'),
            ('Closed 10/28 — venue reply (inquiry 10/20)', 'date not confirmed'),
            ('Closed 10/28 — venue reply\nInquiry 10/20', 'date not confirmed'),
        )
        for value, checked in cases:
            with self.subTest(value=value):
                note = B.fact_provenance(v, value, self.today)
                self.assertIn(f'Venue reply · {checked}', note)
                self.assertNotIn('10/28', note)
                self.assertNotIn('10/20', note)
                self.assertNotIn('Official source', note)
                self.assertNotIn('href=', note)
        for value in ('Closed 10/28 (awaiting official hotel reply)',
                      'Drop-in (after an email reply from staff)'):
            with self.subTest(value=value):
                note = B.fact_provenance(v, value, self.today)
                self.assertNotIn('Venue reply', note)
                self.assertIn(f'href="{B.E(v["source"])}"', note)

    def test_conflicting_access_is_unresolved_not_a_checklist_claim(self):
        v = self.by_slug['paradise-hotel-busan']
        self.assertTrue(B.access_conflict(v))
        rows = [row for _, values in B.fact_groups(v, self.today) for row in values]
        self.assertTrue(any(key == 'Visitor access' and value.startswith(B.UNKNOWN) for key, value in rows))
        for key, value in v['facts']:
            if key in ('Who can use', 'Non-guests'):
                self.assertIn((key, value), rows)
                self.assertIn(B.E(value) if key == 'Who can use' else 'Non-guests:</strong> Not confirmed yet',
                              B.venue_facts(v, self.today))
        self.assertNotIn('No. Hotel guests only.', B.venue_contents(v, self.today))

    def test_sauna_package_fields_reach_glance(self):
        packages = [v for v in self.venues if v['kind_key'] == 'sauna' and 'public_access' in B.FOREIGNER.get(v['slug'], {})]
        self.assertEqual(len(packages), 10)
        self.assertEqual(len(B.SAUNA_PKG_KEYS), 11)
        for v in packages:
            groups = dict(B.fact_groups(v, self.today))
            glance = self.site.pages[f'/finder/{v["slug"]}/'].split('id="glance-heading"', 1)[1].split('</section>', 1)[0]
            outputs = (glance,)  # list cards are headline-only since PR #62
            for key, label in B.SAUNA_PKG_KEYS:
                with self.subTest(venue=v['slug'], key=key):
                    value = B.FOREIGNER[v['slug']][key]
                    value = value if B._is_confirmed(value) else B.UNKNOWN
                    group = 'Hours & Closed' if key in ('last_entry', 'closures') else 'Visitor / Tattoo rules' if key in ('scrub_fee', 'age_tattoo_attire') else 'Access / Booking'
                    self.assertIn((label, value), groups[group])
                    pending = {
                        'park-hyatt-seoul': {'closures'},
                        'sisu-house': {'full_price', 'last_entry', 'closures'},
                        'solo-sauna-repo-noryangjin': {'full_price', 'last_entry', 'closures'},
                    }
                    rendered = B.UNKNOWN if key in pending.get(v['slug'], set()) else value
                    for output in outputs:
                        self.assertIn(f'<strong>{B.E(label)}:</strong> {B.E(rendered)}', output)

    def test_access_decisions_split_dropin_from_sauna(self):
        boxes = [v for v in self.venues if v['kind_key'] == 'box']
        saunas = [v for v in self.venues if v['kind_key'] == 'sauna']
        decs = {v['slug']: B.access_decisions(v, self.today) for v in self.venues}

        # Legacy startswith("yes") drop-in set documents the pre-existing mix being split.
        legacy = [v for v in self.venues if (B.FOREIGNER.get(v['slug'], {}).get('dropin') or '').strip().lower().startswith('yes')]
        self.assertEqual(len(legacy), 16)
        self.assertEqual(sum(v['kind_key'] == 'sauna' for v in legacy), 11)
        # Six of those positive drop-ins rest on a source claim, not an official fact.
        source_claim = [v for v in legacy if B.evidence_status(v, (B.FOREIGNER.get(v['slug'], {}).get('dropin') or '')) == 'source_claim']
        self.assertEqual(len(source_claim), 6)

        # Gym drop-in is boxes only and positive only with official support.
        gym_yes = [v['slug'] for v in boxes if decs[v['slug']]['gym_drop_in'].status == 'yes']
        self.assertEqual(set(gym_yes), {'crossfit-hannam', 'crossfit-zest', 'crossfit-super-sapiens', 'crossfit-kilogram-tribe'})
        self.assertTrue(all(decs[v['slug']]['gym_drop_in'].status != 'yes' for v in saunas))

        # Sauna non-guest entry: yes / conditional / no; source-claim positives stay unknown.
        yes = [v['slug'] for v in saunas if decs[v['slug']]['sauna_non_guest'].status == 'yes']
        cond = [v['slug'] for v in saunas if decs[v['slug']]['sauna_non_guest'].status == 'conditional']
        no = [v['slug'] for v in saunas if decs[v['slug']]['sauna_non_guest'].status == 'no']
        self.assertEqual(set(yes), {'commodore-hotel-busan', 'orakai-cheonggyesan', 'heosimcheong-busan', 'termeden-icheon', 'spa-haesurang-busan'})
        self.assertEqual(set(cond), {'sisu-house', 'solo-sauna-repo-noryangjin'})
        self.assertEqual(len(no), 9)
        for v in saunas:
            if decs[v['slug']]['sauna_non_guest'].status == 'yes':
                raw = B.FOREIGNER.get(v['slug'], {}).get('public_access') or B.FOREIGNER.get(v['slug'], {}).get('dropin') or ''
                self.assertEqual(B.evidence_status(v, raw), 'fact', v['slug'])

        # data-* attributes: drop-in cards are boxes, visitor cards are saunas.
        for tag, a in Elements(self.site.pages['/finder/']).elements:
            if tag == 'article' and 'data-slug' in a:
                if a['data-dropin'] == '1':
                    self.assertEqual(a['data-type'], 'box')
                if a['data-visitor'] == '1':
                    self.assertEqual(a['data-type'], 'sauna')

        # English alone no longer grants access.
        for slug in ('holis-training-club', 'heyday-cultures-crossfit'):
            self.assertEqual(decs[slug]['sauna_non_guest'].status, 'unknown')
            self.assertNotIn('data-visitor="1"', B.venue_card(self.by_slug[slug], self.today))

    def test_box_guide_dropin_equals_gym_dropin_yes_set(self):
        boxes = [v for v in self.venues if v['kind_key'] == 'box']
        yes = [v['slug'] for v in boxes if B.access_decisions(v, self.today)['gym_drop_in'].status == 'yes']
        guide = self.site.pages['/guides/crossfit-hyrox-drop-in-korea/']
        table = guide.split('<table class="facts">', 1)[1].split('</table>', 1)[0]
        self.assertEqual(re.findall(r'href="/finder/([^"]+)/"', table), yes)

    @patch.dict(B.CLOSED_ALL, {'park-hyatt-seoul': PARK_NOVEMBER})
    def test_closed_days_expire(self):
        import datetime as _dt
        before = B.active_closed(_dt.date(2026, 10, 28))
        self.assertIn('termeden-icheon', before); self.assertIn('park-hyatt-seoul', before)
        after = B.active_closed(_dt.date(2026, 10, 29))
        self.assertNotIn('termeden-icheon', after); self.assertIn('park-hyatt-seoul', after)
        later = B.active_closed(_dt.date(2026, 11, 13))
        self.assertNotIn('park-hyatt-seoul', later); self.assertIn('grand-josun-busan', later)
        self.assertNotIn('orakai-cheonggyesan', B.active_closed(_dt.date(2026, 12, 15)))

    def test_closed_on_field_and_guide(self):
        slugs = {v['slug'] for v in self.venues}
        self.assertTrue(set(B.active_closed(self.today)) <= slugs)
        self.assertIn('grand-josun-busan', B.CLOSED_ALL)
        for c in B.active_closed(self.today).values():
            self.assertTrue(c['closed'] and c['url'].startswith('http') and c['source'])
            B.ymd(c['checked'])
            self.assertNotIn('naver', c['url'])
        guide = self.site.pages['/guides/closed-days-korea/']
        table = guide.split('<tbody>', 1)[1].split('</tbody>', 1)[0]
        self.assertIn('Only places we’ve confirmed', guide)
        for v in self.venues:
            page = self.site.pages[f"/finder/{v['slug']}/"]
            self.assertIn('<th>Closed on</th>', page)
            self.assertEqual(f'href="/finder/{v["slug"]}/"' in table, v['slug'] in B.active_closed(self.today), v['slug'])
            if v['slug'] in B.active_closed(self.today):
                self.assertIn(B.dot(B.ymd(B.active_closed(self.today)[v['slug']]['checked'])), page)
            else:
                self.assertIn('Check before you go', page)

    def test_upstream_checklists_show_unconfirmed_conditions(self):
        for v in self.venues:
            values = B.FOREIGNER.get(v['slug'], {})
            keys = B.SAUNA_PKG_KEYS if v['kind_key'] == 'sauna' and 'public_access' in values else B.FCHK_KEYS
            checklist = B.fchk(v, self.today)
            self.assertIn('Foreigner &amp; visitor access checklist', checklist)
            self.assertEqual(checklist.count('<tr>'), len(keys))
            for key, label in keys:
                value = values.get(key, '')
                if not B._is_confirmed(value):
                    self.assertIn(f'<tr><th>{B.E(label)}</th><td class="unk">Not confirmed</td></tr>', checklist)
                elif not B.price_or_schedule(key, value):
                    cell = f'<td>{B.E(value)}{B.fact_provenance(v, value, self.today)}</td>'
                    self.assertIn(f'<tr><th>{B.E(label)}</th>{cell}</tr>', checklist)

    def test_visitor_guide_tables_account_for_each_candidate(self):
        saunas = [v for v in self.venues if v['kind_key'] == 'sauna']
        hotels = [v for v in saunas if v.get('sub') == 'hotel']
        boxes = [v for v in self.venues if v['kind_key'] == 'box']
        for slug, inventory, headers in (
                ('tattoo-friendly-saunas-korea', saunas, ('Tattoo rule',)),
                ('hotel-saunas-korea-non-guests', hotels, ('Open to visitors?',)),
                ('crossfit-hyrox-drop-in-korea', boxes, ('Drop-in', 'English'))):
            page = self.site.pages[f'/guides/{slug}/']
            tables = re.findall(r'<table class="facts"[^>]*>(.*?)</table>', page, re.S)
            self.assertEqual(len(tables), len(headers))
            candidates = {f'/finder/{v["slug"]}/' for v in inventory}
            for table, header in zip(tables, headers):
                with self.subTest(guide=slug, column=header):
                    self.assertIn(f'<th>{header}</th>', table)
                    rows = re.findall(r'<tr>.*?</tr>', table.split('<tbody>', 1)[1], re.S)
                    links = re.findall(r'href="(/finder/[^"]+)"', table)
                    self.assertEqual(len(rows), len(set(links)))
                    self.assertEqual(len(rows), len(links))
                    self.assertLessEqual(set(links), candidates & self.site.pages.keys())
                    for entry in rows:
                        self.assertIn('Checked ', entry)
                        self.assertRegex(entry, r'<a href="https?://[^"]+"[^>]*>Official source · ')
            # The answer guide carries exactly one denominator section: C + U + P == D.
            sec = re.search(
                r'<section class="guide-table" data-denominator="(\d+)" data-confirmed="(\d+)" '
                r'data-unconfirmed="(\d+)" data-pending="(\d+)">', page)
            self.assertIsNotNone(sec, slug)
            d, c, u, p = map(int, sec.groups())
            self.assertEqual(d, len(inventory))
            self.assertEqual(c + u + p, d)

    def test_cards_use_three_groups_and_details_keep_actions_and_safety(self):
        for v in self.venues:
            card = B.venue_card(v, self.today)
            self.assertEqual(card.count('<dt>'), 0)  # headline-only list cards (PR #62)
            self.assertIn(B.price_short(v), card)
            self.assertNotIn('<table', card)
            self.assertIn(f'href="/finder/{v["slug"]}/"', card)
            self.assertIn('fact-source', card)
            self.assertIn('Checked ', card)
            self.assertIn('card-placeholder' if B.venue_image_path(v) is None else f'/assets/venue-sketch/{v["slug"]}.', card)
            page = self.site.pages[f'/finder/{v["slug"]}/']
            self.assertIn(B.E(B.map_url(v)), page)
            self.assertLess(page.index('detail-actions'), page.index('detail-glance'))
            self.assertLess(page.index('detail-glance'), page.index('<table class="facts">'))
            if v['kind_key'] == 'sauna':
                self.assertIn(B.SAFETY, page)
        v = {**self.venues[0], 'last_verified': self.today - dt.timedelta(days=91)}
        self.assertIn('Outdated', B.v_badges(v, self.today))

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for browser-free interaction checks')
    def test_url_filters_list_sorting_reset_and_empty_results_without_map(self):
        # Build the double from the real generated attributes so JS/data drift fails.
        page = self.site.pages['/finder/']
        elements = Elements(page).elements
        payload = {'script': (ROOT / 'site/static/js/finder.js').read_text(),
                   'elements': elements,
                   'confirmedSlugs': sorted(v['slug'] for v in self.venues if v['price'])}
        run = subprocess.run(['node', '-e', JS_CHECKS], input=json.dumps(payload), text=True, capture_output=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('interaction checks OK', run.stdout)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for browser-free interaction checks')
    def test_lang_switch_keeps_valid_filters_without_query(self):
        payload = {'script': (ROOT / 'site/static/js/finder.js').read_text(),
                   'elements': Elements(self.site.pages['/finder/']).elements}
        run = subprocess.run(['node', '-e', JS_LANG_CHECKS], input=json.dumps(payload), text=True, capture_output=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('lang & jump checks OK', run.stdout)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for browser-free interaction checks')
    def test_empty_guidance_releases_one_filter_and_shows_unconfirmed(self):
        cards = {
            'a': {'city': 'seoul', 'sunday': 'yes'},
            'b': {'city': 'seoul', 'sunday': 'unk'},
            'c': {'city': 'busan', 'sunday': 'unk'},
        }
        scenarios = [
            {'name': 'sunday-no', 'cards': _finder_elements(cards), 'search': '?city=seoul&sunday=no',
             'visible': 0, 'releaseKey': 'sunday', 'unconfirmed': True, 'clickUnconfirmed': True,
             'afterUnconfirmed': ['b']},
            {'name': 'price-one', 'cards': _finder_elements({'a': {'city': 'seoul', 'price': 0}, 'b': {'city': 'busan', 'price': 0}}),
             'search': '?price=1', 'visible': 0, 'releaseKey': 'price', 'unconfirmed': False,
             'clickRelease': True, 'afterRelease': 2},
        ]
        payload = {'script': (ROOT / 'site/static/js/finder.js').read_text(), 'scenarios': scenarios}
        run = subprocess.run(['node', '-e', JS_EMPTY_CHECKS], input=json.dumps(payload), text=True, capture_output=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('empty guidance checks OK', run.stdout)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for browser-free interaction checks')
    def test_map_closes_open_preview_when_card_hides(self):
        payload = {'script': (ROOT / 'site/static/js/finder-map.js').read_text()}
        run = subprocess.run(['node', '-e', JS_MAP_CHECKS], input=json.dumps(payload), text=True, capture_output=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('map close checks OK', run.stdout)

    def test_closure_schedule_dates_until_and_unconfirmed_honesty(self):
        by_slug = self.by_slug
        ora = B.closure_schedule(by_slug['orakai-cheonggyesan'], self.today)
        self.assertEqual(ora.occurrences, ['2026-10-12', '2026-11-09', '2026-12-14'])
        self.assertEqual(ora.until, '2026-12-14')
        self.assertTrue(ora.has_schedule)
        sapiens = B.closure_schedule(by_slug['crossfit-super-sapiens'], self.today)
        self.assertTrue(sapiens.sunday_closure)
        self.assertTrue(sapiens.has_schedule)
        # park-hyatt's closure is dated after the Explorer today; use a later today.
        self.assertEqual(B.closure_schedule(by_slug['park-hyatt-seoul'], dt.date(2026, 12, 25)).until, '2027-12-09')
        # A venue with no confirmed schedule must not claim open/closed.
        for v in self.venues:
            if not B.closure_schedule(v, self.today).has_schedule:
                page = self.site.pages[f'/finder/{v["slug"]}/']
                self.assertNotIn('영업 중', page)
                self.assertNotIn('Open now', page)

    def test_copy_name_addr_and_detail_action_labels(self):
        copied, missing = 0, 0
        for v in self.venues:
            page = self.site.pages[f'/finder/{v["slug"]}/']
            info = B.copy_name_addr(v)
            if info:
                copied += 1
                self.assertIn('id="copy-name-addr"', page)
                self.assertNotIn('navigator.geolocation', page)
                self.assertNotIn('fetch(', page)
                name, addr = info
                self.assertNotIn('@', addr)
                self.assertNotRegex(name + '\n' + addr, r'0\d{1,2}[-.\s]?\d{3,4}[-.\s]?\d{4}')
            else:
                missing += 1
                self.assertNotIn('id="copy-name-addr"', page)
            actions = page.split('<div class="btnrow detail-actions">', 1)[1].split('</div>', 1)[0]
            for tag, a in Elements(actions).elements:
                if tag == 'a':
                    self.assertEqual(set(a.get('rel', '').split()), {'noopener', 'noreferrer'})
                    self.assertNotIn('accounts.google.com', a.get('href', ''))
            self.assertIn('detail.js', page)
        self.assertGreater(copied, 0)
        self.assertGreater(missing, 0)

    def test_detail_visit_date_keeps_confirmed_sunday_status(self):
        payload = {'script': (ROOT / 'site/static/js/detail.js').read_text()}
        run = subprocess.run(['node', '-e', JS_DETAIL_CHECKS], input=json.dumps(payload), text=True,
                             capture_output=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('detail visit-date checks OK', run.stdout)

    def test_unconfirmed_english_support_stays_in_glance(self):
        # An unconfirmed English-support row must still surface on the first screen
        # as "pending", not be omitted just because a pending row exists.
        for slug in ('orakai-cheonggyesan', 'solo-sauna-repo-noryangjin'):
            page = self.site.pages[f'/finder/{slug}/']
            self.assertIn('<strong>English support:</strong> Not confirmed yet', page)
        # A confirmed English row stays visible once and does not duplicate the glance.
        v = self.by_slug['holis-training-club']
        self.assertIn(B.access_decisions(v, self.today)['english_support'].status, ('yes', 'conditional', 'no'))
        page = self.site.pages['/finder/holis-training-club/']
        self.assertEqual(page.count('<strong>English support:</strong>'), 1)


FINDER_HARNESS = r'''
const assert = require('node:assert/strict');
const vm = require('node:vm');
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
class Element {
  constructor(attrs = {}) {
    this.attrs = {...attrs}; this.dataset = {}; this.children = []; this.events = {};
    this.textContent = ''; this.type = attrs.type || ''; this.value = ''; this.checked = false; this.search = '';
    Object.entries(attrs).forEach(([key, val]) => { if (key.startsWith('data-')) this.dataset[key.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = val; });
  }
  get hidden() { return this.hasAttribute('hidden'); }
  set hidden(value) { if (value) this.attrs.hidden = ''; else delete this.attrs.hidden; }
  hasAttribute(key) { return key in this.attrs; }
  getAttribute(key) { return this.attrs[key]; }
  setAttribute(key, val) { this.attrs[key] = val; }
  addEventListener(name, fn) { (this.events[name] ||= []).push(fn); }
  fire(name, props = {}) { (this.events[name] || []).forEach(fn => fn({preventDefault() {}, ...props})); }
  appendChild(node) { this.children = this.children.filter(n => n !== node); this.children.push(node); }
  closest() { return this.group; }
  querySelectorAll() { return this.children; }
  scrollIntoView() { throw new Error('Explorer must never force scrolling'); }
}
function boot(search = '', missing = []) {
  const ids = {}, cards = [], buttons = [], resets = [], countLabels = [], langLinks = [];
  let form, group;
  input.elements.forEach(([tag, attrs]) => {
    if (missing.includes(attrs.id) || missing.includes(attrs.class)) return;
    const el = new Element(attrs);
    if (attrs.id) ids[attrs.id] = el;
    if ('data-slug' in attrs) cards.push(el);
    if ('data-reset' in attrs) resets.push(el);
    if ('data-seg' in attrs) group = el;
    if (tag === 'button' && 'data-v' in attrs) { el.group = group; buttons.push(el); }
    if (attrs.class === 'filters') form = el;
    if ('data-count' in attrs) countLabels.push(el);
    if ('hreflang' in attrs) langLinks.push(el);
  });
  if (ids['finder-list']) ids['finder-list'].children = cards.slice();
  const window = new Element();
  const location = {pathname: '/finder/', search, hash: '#main'};
  const history = {replaceState(a, b, url) { const parsed = new URL(url, 'https://example.invalid'); location.search = parsed.search; location.hash = parsed.hash; }};
  const document = {getElementById: id => ids[id] || null,
    querySelector: selector => selector === '.filters' ? form : null,
    querySelectorAll: selector => {
      if (selector === '[data-reset]') return resets;
      if (selector === '[data-seg] button') return buttons;
      if (selector === '[data-count]') return countLabels;
      if (selector === '.lang-switch a') return langLinks;
      const match = selector.match(/data-seg="(city|type)"/);
      if (match) return buttons.filter(b => b.group.dataset.seg === match[1]);
      throw new Error('Unhandled selector: ' + selector);
    }};
  vm.runInNewContext(input.script, {document, window, location, history, URLSearchParams});
  const visible = () => cards.filter(c => !c.hidden);
  const click = (name, value) => buttons.find(b => b.group.dataset.seg === name && b.dataset.v === value).fire('click');
  const change = (key, value) => { const field = ids['f-' + key]; if (field.type === 'checkbox') field.checked = value; else field.value = value; field.fire(key === 'q' ? 'input' : 'change'); };
  const reset = () => resets[0].fire('click');
  return {ids, cards, buttons, visible, click, change, reset, location, window, form, countLabels, langLinks};
}
'''

JS_CHECKS = FINDER_HARNESS + r'''
const s = boot();
assert.ok(s.cards.length > 0);
assert.equal(s.visible().length, s.cards.length);
assert.equal(s.ids['finder-list'].hidden, false);
assert.equal(s.ids['f-empty'].hidden, true);
for (const city of ['seoul','busan','jeju','gyeonggi','']) {
  s.click('city', city);
  assert.equal(s.visible().length, s.cards.filter(c => !city || c.dataset.city === city).length);
  s.buttons.filter(b => b.group.dataset.seg === 'city').forEach(b => assert.equal(b.attrs['aria-pressed'], String(b.dataset.v === city)));
}
s.click('type', 'sauna');
assert.equal(s.visible().length, s.cards.filter(c => c.dataset.type === 'sauna').length);
s.change('sunday', 'yes');
assert.equal(s.visible().length, s.cards.filter(c => c.dataset.type === 'sauna' && c.dataset.sunday === 'yes').length);
s.reset();
for (const key of ['cf', 'hyrox', 'price']) {
  s.change(key, true);
  assert.equal(s.visible().length, s.cards.filter(c => c.dataset[key] === '1').length);
  s.reset();
}
s.change('q', '  BUSAN  ');
assert.equal(s.visible().length, s.cards.filter(c => c.dataset.name.includes('busan')).length);
s.change('q', 'no matching venue fixture');
assert.equal(s.visible().length, 0); assert.equal(s.ids['f-empty'].hidden, false);
assert.equal(s.ids['f-count'].textContent, '0 places');
assert.equal(s.ids['finder-list'].hidden, false);
s.reset();
assert.equal(s.visible().length, s.cards.length);
assert.equal(s.location.search, ''); assert.equal(s.location.hash, '#main');
s.change('sub', 'hotel'); s.change('price', true); s.change('sort', 'name');
assert.equal(s.ids['f-more-count'].textContent, '(3 applied)');
assert.equal(s.visible().length, s.cards.filter(c => c.dataset.sub === 'hotel' && c.dataset.price === '1').length);
assert.ok(s.location.search.includes('sub=hotel'));
const titles = s.ids['finder-list'].children.map(c => c.dataset.title);
assert.deepEqual(titles, titles.slice().sort((a,b) => a.localeCompare(b, 'en')));
s.reset();
assert.deepEqual(s.ids['finder-list'].children, s.cards);
const priced = boot('?price=1');
assert.equal(priced.ids['f-price'].checked, true);
assert.deepEqual(priced.visible().map(c => c.dataset.slug).sort(), input.confirmedSlugs);
priced.reset();
assert.deepEqual(priced.visible(), priced.cards);
assert.equal(priced.location.search, '');
const restored = boot('?city=seoul&type=sauna&price=1&sort=date');
assert.equal(restored.visible().length, restored.cards.filter(c => c.dataset.city === 'seoul' && c.dataset.type === 'sauna' && c.dataset.price === '1').length);
assert.equal(restored.ids['f-more-count'].textContent, '(2 applied)');
assert.equal(restored.ids['f-price'].checked, true);
const dates = restored.ids['finder-list'].children.map(c => c.dataset.date);
assert.deepEqual(dates, dates.slice().sort((a,b) => b.localeCompare(a)));
restored.location.search = '?city=jeju'; restored.window.fire('popstate');
assert.equal(restored.visible().length, restored.cards.filter(c => c.dataset.city === 'jeju').length);
assert.equal(restored.ids['f-more-count'].textContent, '');
const invalid = boot('?city=invalid&sort=invalid&price=yes');
assert.equal(invalid.visible().length, invalid.cards.length);
assert.equal(invalid.ids['f-sort'].value, '');
let prevented = false;
s.form.fire('submit', {preventDefault() { prevented = true; }});
assert.equal(prevented, true);
// The script must also tolerate absent containers and optional controls.
boot('', ['finder-list']);
const minimal = boot('?city=busan', ['filters', 'f-count', 'f-empty', 'f-more-count',
  'f-sub', 'f-sort', 'f-q', 'f-sunday', 'f-price', 'f-hyrox', 'f-cf']);
assert.equal(minimal.visible().length, minimal.cards.filter(c => c.dataset.city === 'busan').length);
minimal.reset(); assert.equal(minimal.visible().length, minimal.cards.length);
s.change('dropin', true);
assert.ok(s.visible().length > 0);
assert.ok(s.visible().every(c => c.dataset.type === 'box'));
s.reset();
s.change('visitor', true);
assert.ok(s.visible().length > 0);
assert.ok(s.visible().every(c => c.dataset.type === 'sauna'));
s.reset();
assert.ok(s.ids['f-cold'].hasAttribute('disabled'));
console.log('interaction checks OK');
'''


JS_LANG_CHECKS = FINDER_HARNESS + r'''
const jump = (state, city) => state.countLabels.find(l => (l.attrs['data-count-for'] || '') === city);
let s = boot('?city=seoul&type=box&dropin=1&view=map');
assert.equal(s.langLinks.find(a => a.attrs.hreflang === 'ko').search, '?city=seoul&type=box&dropin=1&view=map');
assert.equal(s.langLinks.find(a => a.attrs.hreflang === 'en').search, '?city=seoul&type=box&dropin=1&view=map');
assert.ok(!s.langLinks.find(a => a.attrs.hreflang === 'ko').search.includes('q='));
s.reset();
assert.equal(s.langLinks.find(a => a.attrs.hreflang === 'ko').search, '');
s.location.search = '?type=sauna&sunday=yes'; s.window.fire('popstate');
assert.equal(s.langLinks.find(a => a.attrs.hreflang === 'ko').search, '?type=sauna&sunday=yes');
s.location.search = '?city=invalid&x=1&q=tracked'; s.window.fire('popstate');
assert.equal(s.langLinks.find(a => a.attrs.hreflang === 'ko').search, '');
const fresh = boot('');
assert.equal(fresh.ids['f-count'].textContent, jump(fresh, '').textContent);
fresh.click('type', 'sauna');
assert.equal(fresh.ids['f-count'].textContent, jump(fresh, '').textContent);
const seoul = boot('?city=seoul');
assert.equal(seoul.ids['f-count'].textContent, jump(seoul, 'seoul').textContent);
assert.equal(seoul.ids['f-count'].textContent, jump(seoul, '').textContent);
console.log('lang & jump checks OK');
'''


JS_EMPTY_CHECKS = FINDER_HARNESS + r'''
for (const sc of input.scenarios) {
  input.elements = sc.cards;
  const state = boot(sc.search);
  assert.equal(state.visible().length, sc.visible, sc.name);
  assert.equal(state.ids['f-empty'].hidden, sc.visible !== 0, sc.name);
  assert.equal(state.ids['f-release-one'].hidden, !sc.releaseKey, sc.name);
  if (sc.releaseKey) assert.equal(state.ids['f-release-one'].dataset.releaseKey, sc.releaseKey, sc.name);
  assert.equal(state.ids['f-show-unconfirmed'].hidden, !sc.unconfirmed, sc.name);
  if (sc.clickRelease) {
    state.ids['f-release-one'].fire('click');
    assert.equal(state.visible().length, sc.afterRelease, sc.name);
  }
  if (sc.clickUnconfirmed) {
    state.ids['f-show-unconfirmed'].fire('click');
    assert.deepEqual(state.visible().map(c => c.dataset.slug).sort(), sc.afterUnconfirmed, sc.name);
  }
}
console.log('empty guidance checks OK');
'''


JS_MAP_CHECKS = r'''
const assert = require('node:assert/strict');
const vm = require('node:vm');
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
class MapEl {
  constructor(attrs = {}) {
    this.attrs = {...attrs}; this.dataset = {}; this.children = []; this.events = {}; this.style = {}; this.clientWidth = 400;
    Object.entries(attrs).forEach(([k, v]) => { if (k.startsWith('data-')) this.dataset[k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = v; });
  }
  get hidden() { return this.hasAttribute('hidden'); }
  set hidden(v) { if (v) this.attrs.hidden = ''; else delete this.attrs.hidden; }
  hasAttribute(k) { return k in this.attrs; }
  getAttribute(k) { return this.attrs[k]; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(n, fn) { (this.events[n] ||= []).push(fn); }
  querySelectorAll(sel) {
    if (sel === '.venue-card') return this.children.filter(c => c.cls === 'venue-card');
    if (sel === '[data-sheet]') return this.children.filter(c => 'data-sheet' in c.attrs);
    if (sel === '.place-pin') return this.children.filter(c => c.cls === 'place-pin');
    return [];
  }
  querySelector(sel) {
    if (sel === '[data-sheet]:not([hidden])') return this.children.find(c => 'data-sheet' in c.attrs && !c.hidden) || null;
    if (sel === '.map-frame') return this.mapFrame || null;
    return null;
  }
  closest() { return null; }
  setPointerCapture() {}
}
const map = new MapEl({id: 'place-map'});
const world = new MapEl({id: 'map-world'});
const sheet = new MapEl({id: 'place-sheet'});
const list = new MapEl({id: 'finder-list'});
const frame = new MapEl();
map.mapFrame = world.mapFrame = sheet.mapFrame = list.mapFrame = frame;
const cardA = new MapEl({'data-slug': 'a', 'data-city': 'seoul'}); cardA.cls = 'venue-card';
const cardB = new MapEl({'data-slug': 'b', 'data-city': 'busan'}); cardB.cls = 'venue-card';
list.children = [cardA, cardB];
const panelA = new MapEl({'data-sheet': 'a', 'hidden': ''});
const panelB = new MapEl({'data-sheet': 'b', 'hidden': ''});
sheet.children = [panelA, panelB]; sheet.hidden = true;
const pinA = new MapEl({'data-pin-slug': 'a', 'data-place': 'gangnam-gu, seoul'}); pinA.cls = 'place-pin';
const pinB = new MapEl({'data-pin-slug': 'b', 'data-place': 'haeundae-gu, busan'}); pinB.cls = 'place-pin';
let observerCallback = null;
class MutationObserver { constructor(cb) { observerCallback = cb; } observe() {} }
const document = {
  getElementById: id => ({'place-map': map, 'map-world': world, 'place-sheet': sheet, 'finder-list': list,
    'sheet-close': new MapEl({'id': 'sheet-close'}), 'map-zoom-in': null, 'map-zoom-out': null}[id] || null),
  querySelectorAll: sel => sel === '.place-pin' ? [pinA, pinB] : [],
  querySelector: sel => sel === '.map-frame' ? frame : null,
  addEventListener() {},
};
vm.runInNewContext(input.script, {document, window: {MutationObserver}, MutationObserver});
assert.equal(typeof observerCallback, 'function');
panelA.hidden = false; sheet.hidden = false;
cardA.hidden = true;
observerCallback();
assert.equal(sheet.hidden, true);
assert.equal(panelA.hidden, true);
assert.equal(panelB.hidden, true);
console.log('map close checks OK');
'''


JS_DETAIL_CHECKS = r'''
const assert = require('node:assert/strict');
const vm = require('node:vm');
const payload = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
class DEl {
  constructor(attrs = {}) { this.attrs = {...attrs}; this.events = {}; this.textContent = ''; this.value = ''; this.hidden = false; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  addEventListener(n, fn) { (this.events[n] ||= []).push(fn); }
  fire(n) { (this.events[n] || []).forEach(fn => fn()); }
}
function statusFor(attrs, iso, lang) {
  const box = new DEl(attrs);
  const input = new DEl(); const status = new DEl();
  const document = {
    documentElement: { lang },
    getElementById: id => ({'visit-date': box, 'visit-date-input': input, 'visit-date-status': status}[id] || null),
  };
  vm.runInNewContext(payload.script, { document, navigator: {} });
  input.value = iso; input.fire('change');
  return status.textContent;
}
// Confirmed Sunday 'no' from structured evidence (no closed_days record) must
// stay "closed", matching the server-rendered default line.
assert.equal(statusFor({'data-sunday': 'no', 'data-sunday-closure': '0'}, '2026-10-25', 'en'),
  'Closed on Sundays — confirmed.');
assert.equal(statusFor({'data-sunday': 'no', 'data-sunday-closure': '0'}, '2026-10-25', 'ko'),
  '일요일 휴무가 확인됐어요.');
// Sunday closure record keeps working, and Sunday 'yes' is not downgraded.
assert.equal(statusFor({'data-sunday': 'no', 'data-sunday-closure': '1'}, '2026-10-25', 'en'),
  'Closed on Sundays — confirmed.');
assert.equal(statusFor({'data-sunday': 'yes'}, '2026-10-25', 'en'),
  'Open on Sundays — confirmed.');
assert.equal(statusFor({'data-sunday': 'yes', 'data-occurrences': '2026-10-25'}, '2026-10-25', 'en'),
  'This date is a confirmed closed day.');
assert.equal(statusFor({'data-sunday': 'unk', 'data-until': '2026-10-01'}, '2026-11-02', 'en'),
  'Closure info covers an earlier range — check before you go.');
assert.equal(statusFor({'data-sunday': 'unk'}, '2026-11-02', 'en'),
  'Check before you go.');
console.log('detail visit-date checks OK');
'''


def _finder_elements(cards):
    """Minimal finder-page DOM double for empty-guidance interaction checks."""
    els = [('form', {'class': 'filters'})]
    for group, values in (('city', ['', 'seoul', 'busan']), ('type', ['', 'box', 'sauna'])):
        els.append(('div', {'data-seg': group}))
        for value in values:
            els.append(('button', {'type': 'button', 'data-v': value}))
    for fid, typ in (('f-q', 'search'), ('f-sub', 'select'), ('f-sort', 'select'), ('f-sunday', 'select')):
        els.append(('input' if typ == 'search' else 'select', {'id': fid, 'type': typ}))
    for fid in ('f-price', 'f-hyrox', 'f-cf', 'f-dropin', 'f-cold', 'f-visitor'):
        els.append(('input', {'id': fid, 'type': 'checkbox'}))
    els.append(('p', {'id': 'f-count'}))
    els.append(('span', {'id': 'f-more-count'}))
    els.append(('div', {'id': 'f-empty', 'hidden': ''}))
    els.append(('p', {'id': 'f-no-match'}))
    els.append(('p', {'id': 'f-no-sunday'}))
    els.append(('p', {'id': 'f-empty-hint'}))
    els.append(('button', {'id': 'f-release-one', 'data-release-key': '', 'hidden': ''}))
    els.append(('button', {'id': 'f-show-unconfirmed', 'data-unconfirmed-key': 'sunday', 'hidden': ''}))
    els.append(('button', {'data-reset': ''}))
    els.append(('div', {'id': 'finder-list'}))
    for slug, d in cards.items():
        els.append(('article', {
            'data-slug': slug, 'data-city': d.get('city', 'seoul'), 'data-type': d.get('type', 'box'),
            'data-sub': d.get('sub', ''), 'data-sunday': d.get('sunday', 'unk'),
            'data-price': str(d.get('price', 0)), 'data-hyrox': '0', 'data-cf': '0',
            'data-dropin': str(d.get('dropin', 0)), 'data-cold': '0', 'data-visitor': str(d.get('visitor', 0)),
            'data-name': d.get('name', slug), 'data-title': slug, 'data-date': '2026-01-01', 'data-order': '0'}))
    for city in ('', 'seoul', 'busan'):
        els.append(('button', {'id': 'jump-' + (city or 'all'), 'data-city': city}))
        els.append(('span', {'data-count': '', 'data-count-for': city}))
    els.append(('a', {'href': '/ko/finder/', 'hreflang': 'ko'}))
    els.append(('a', {'href': '/finder/', 'hreflang': 'en'}))
    return els


SUNDAY_CHECKS = FINDER_HARNESS + r'''
function check(state, status, slugs) {
  assert.equal(state.ids['f-sunday'].value, status);
  assert.deepEqual(state.visible().map(card => card.dataset.slug).sort(), slugs);
  assert.equal(state.ids['f-count'].textContent, slugs.length + (slugs.length === 1 ? ' place' : ' places'));
}
const yes = ['fixture-sunday-open'];
const no = ['fixture-shim', 'fixture-sunday-closed'];
const unknown = ['fixture-branch', 'fixture-compound', 'fixture-conflict', 'fixture-korean',
  'fixture-reply', 'fixture-reply-closure', 'fixture-temporary'];
for (const [status, slugs] of Object.entries({yes, no, unk: unknown})) {
  check(boot('?sunday=' + status), status, slugs);
}
const combined = boot('?type=box&sunday=no');
check(combined, 'no', ['fixture-shim']);
assert.equal(combined.buttons.find(b => b.group.dataset.seg === 'type' && b.dataset.v === 'box').attrs['aria-pressed'], 'true');
combined.location.search = '?sunday=unk'; combined.window.fire('popstate');
check(combined, 'unk', unknown);
combined.reset();
check(combined, '', [...yes, ...no, ...unknown].sort());
assert.equal(combined.location.search, '');
'''


@pytest.mark.skipif(not shutil.which('node'), reason='Node is needed for browser-free interaction checks')
def test_sunday_deep_links_with_dated_evidence(tmp_path, monkeypatch):
    pages = sunday_fixture_pages(tmp_path, monkeypatch, sunday_fixture_cases())
    payload = {'script': (ROOT / 'site/static/js/finder.js').read_text(),
               'elements': Elements(pages['/finder/']).elements}
    run = subprocess.run(['node', '-e', SUNDAY_CHECKS], input=json.dumps(payload), text=True,
                         capture_output=True, timeout=20)
    assert run.returncode == 0, run.stdout + run.stderr


if __name__ == '__main__':
    unittest.main()


class NoMapHelpers(unittest.TestCase):
    def test_schematic_helpers_and_data_are_removed(self):
        for name in ('venue_map', 'map_zones', 'map_lattice', 'map_drawing', 'map_pin',
                     'pin_glyph', 'city_tabs'):
            self.assertFalse(hasattr(B, name), name)
        self.assertFalse(any(name.startswith('MAP_') for name in vars(B)))


def _finder_decision_attrs(finder_html):
    attrs = {}
    for tag, a in Elements(finder_html).elements:
        if tag == 'article' and 'data-slug' in a:
            attrs[a['data-slug']] = (a['data-dropin'], a['data-visitor'], a['data-cold'])
    return attrs


def test_decision_parity_between_languages():
    today = dt.date(2026, 10, 23)
    venues, events, *_ = B.load(today)
    site = B.Site(today, True)
    B.LC.set_lang('en')
    B.build(site, venues, events, today)
    B.LC.set_lang('ko')
    B.build(site, B.localize_venues(venues), events, today)
    B.LC.set_lang('en')
    assert _finder_decision_attrs(site.pages['/finder/']) == _finder_decision_attrs(site.pages['/ko/finder/'])
    for v in venues:
        B.LC.set_lang('ko')
        ko_dec = B.access_decisions(B.localize_venues([v])[0], today)
        B.LC.set_lang('en')
        assert ko_dec == B.access_decisions(v, today), v['slug']


@pytest.mark.parametrize('lang', ['en', 'ko'])
def test_compact_plan_and_stale_price_in_finder_and_preview(monkeypatch, lang):
    today = dt.date(2026, 11, 3)
    v = next(v for v in B.load(today)[0] if v['slug'] == 'grand-josun-busan')
    monkeypatch.setattr(B.LC, 'LANG', lang)
    v = B.localize_venues([v])[0]
    v['price_label'] = 'Plan "A" & <B>'
    v['c']['price_hours_evidence'] = {
        'Price': dict(value=v['price_term'], source_kind='official_page',
                      source_url='https://example.org/rates', checked_on='2026-07-01')
    }
    card = B.venue_card(v, today, preview=True)
    assert 'data-price="1"' in card
    full = B.E(f'{v["price_label"]} {v["price"]}')
    for markup in (card, B.place_sheet([v], today), B.fact_strip(v, today), B.mini_card(v, today)):
        assert f'class="price-short" title="{full}"' in markup
        assert '<span aria-hidden="true">₩55,000~</span>' in markup
        assert f'<span class="vh">{full}</span>' in markup
        evidence = markup.split('class="price-evidence">')[1].split('</p>')[0]
        assert f'<b>{B.shown("Price")}</b>' in evidence
        assert ('오래됨' if lang == 'ko' else 'Outdated') in evidence
        assert 'href="https://example.org/rates"' in evidence


def test_structured_sunday_evidence_renders_closed_and_keeps_closure_flag_off():
    # crossfit-zest has sunday_evidence {status: "no"} and no closed_days record,
    # so the Sunday status is confirmed but sunday_closure must stay off. Its check
    # date (2026-12-24) is only valid on/after that date, so build on a later today.
    today = dt.date(2027, 1, 1)
    venues, events, *_ = B.load(today)
    by_slug = {v['slug']: v for v in venues}
    zest = by_slug['crossfit-zest']
    assert zest['sunday'] == 'no'
    sched = B.closure_schedule(zest, today)
    assert sched.sunday == 'no'
    assert sched.sunday_closure is False
    assert sched.has_schedule
    site = B.Site(today, True)
    B.build(site, venues, events, today)
    page = site.pages['/finder/crossfit-zest/']
    assert 'data-sunday="no"' in page
    assert 'data-sunday-closure="0"' in page
    assert 'Closed Sunday (verified)' in page
