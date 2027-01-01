# HANSET venue twin — representative questions

The twin exists to answer these questions with evidence. Each answer is built only from open
`fact` / `source_claim` values; any `unverified` slot makes the criterion "unknown" (never "yes").

| # | Question | Entities · attributes needed | Time rule | Verification rule |
|---|----------|------------------------------|-----------|-------------------|
| Q1 | Which saunas have a **rapid-cold plunge** and let **foreigners** in on a **day pass today**? | facility[rapid_cold_plunge].exists · usage_condition[foreigner].policy · usage_condition[access].policy · price_plan[day_pass/drop_in].amount · hours[closure].closure_rule | facts open at query time; closure rule evaluated for the date | every criterion needs a cited value; guests-only/members access = no; unknown access is not assumed open |
| Q2 | What does a **day pass** cost at branch X on a weekday vs weekend, adult vs child? | price_plan(ticket, scope, audience, duration).amount KRW | price valid on the date (effective_from ≤ d < effective_to) | CSV/directory prices are `source_claim`; ambiguous multi-price matches go to review, never a value |
| Q3 | Is branch X **open now / closed on date D** (regular hours, monthly closure, temporary closure)? | hours[regular, scope].open_hours · hours[closure].closure_rule | same-source change closes the previous period | maintenance/cleaning windows are rejected as opening hours |
| Q4 | Can I enter with a **tattoo**? (allowed / cover_required / not_allowed / conditional) | usage_condition[tattoo].policy | open value | absence of a rule ≠ allowed; stays unverified |
| Q5 | What are the **sauna and cold-plunge temperatures**, and which baths exist (dry/wet sauna, warm, hot, cold, rapid-cold, layout)? | facility[sauna|dry_sauna|wet_sauna].temperature_c / exists · facility[cold_plunge].temperature_c · facility[warm_bath|hot_bath|cold_plunge|ice_bath].exists · facility[layout].bath_list | open value; changes keep history | out-of-range temperatures flagged; no "typical" defaults |
| Q6 | What is the **minimum age** / who may enter (guests only, members, reservation)? | usage_condition[age].min_age · usage_condition[access].policy | open value | from explicit text only |
| Q7 | What **changed** at branch X since date D (price, hours, closure, facilities)? | corrections · facts with effective_to | correction history | each change links old → new fact |

Run Q1: `python3 -m hanset_twin ask --date YYYY-MM-DD`. Summary: `python3 -m hanset_twin report`.

## Extraction rules the questions rely on

- Editorial roundups require the venue name in the quote’s own section (within 600 preceding characters); other sections yield `roundup_other_section`. Bath tokens merge within a page section.
- Privacy/terms pages yield no hours (`policy_page`); 24시간 requires a same-clause operation cue and no retention cue. Portal and policy URLs cannot be venue websites (`not_venue_website`).

- **Day-pass classification (Q1/Q2).** The curated `price_krw` must match an amount with an
  admission cue in `price_note`. Guest rates stay `guest_rate`, courses and memberships stay
  `listed_price`. Q1 still requires non-guest access and a `day_pass` or `drop_in` price.
  Twin reads weekday/weekend scope, adult/child audience and duration from the matching tier.
  For example, `평일 소인 입장 7,000원` is a weekday child admission. Only explicit restrictions
  such as `소인 전용` trigger `day_pass_child_only`. An audience alone cannot establish admission.
  Rental, parking, extension, recurring time rates and add-ons are excluded from day passes.
  Included amenities are allowed. A session under two hours needs explicit entry wording such
  as `입장`, `이용권`, `찜질 이용`, admission, entry, day pass or day use. There is no minimum price.
  Structured evidence retains its validation requirements and supplies no inferred quote.
  Unresolved tiers and provisional prices remain unverified. CSV and directory claims cannot
  become facts through classification.
- **Active-store relevance gate.** Stored HTML must be available; assets and stale feed hours,
  closures and prices are rejected. Other-domain pages must name the venue in their title.
  Evidence quotes must occur in main text or table cells after visitor reviews/comments are removed.
  Rule-derived fields must still match the current field extractor on the quote (same field, not necessarily the same value), or receive `rule_no_longer_matches`;
  scalar tattoo/foreigner policies must also keep the same value (`value_no_longer_matches`), so a value stored by an older rule cannot conflict with the current one.
  Rejections remain auditable candidates; no network requests are made.
- **Portals are never a venue's own site.** Directory/aggregator domains (profile `directories` +
  `aggregator_domains`, e.g. a tourism portal) are subtracted from a venue's own domains, so a portal page
  counts only when its title names the venue (`off_topic_page` otherwise), and no brand entity, website
  or domain external id is derived from a portal URL.
- **Transport timetables are not opening hours.** Times labelled by 운행/셔틀/픽업/배차/shuttle/bus/pick-up
  never become `hours` (fields 1.5.0); such active observations are rejected as `transport_hours`.
- **Break ranges (fields 1.6.0).** Lunch Break/break time/브레이크타임/휴게시간/점심시간/청소시간/cleaning time
  labels drop only their local range; adjacent opening ranges survive. Stored break ranges get `break_hours`.
- **Steam is wet sauna.** Steam sauna/room and 스팀 normalize to 습식; legacy 스팀 candidates and
  bath-list conflict comparisons remain compatible and still map to `wet_sauna.exists`.
- **Policy evidence.** Review-style tattoo/foreigner quotes get `user_review_text`. Foreigner policy
  requires a same-sentence sauna/spa/bath/facility/이용/입장/admission cue, excluding generic pass/passport chrome.
  Explicit 외국인 이용 가능/고객, foreign guests/international visitors, and English staff/availability are supported.
- **Rapid plunge.** An explicitly named 급냉탕/급랭탕/초냉탕 (or rapid/extra-cold/ice-cold plunge)
  states presence by itself — alone, in a bath list, or with a temperature (`급냉탕 5℃`). Negation
  (`없음`, `not available`, `not equipped`) states absence; review/event text is rejected.
  "No mention" (급랭탕 언급/기재/정보 없음, not mentioned) is neither presence nor absence and yields nothing.
  A cold-bath temperature within [1,15]°C with no explicit rapid-plunge name yields only an `unverified`
  review candidate on `rapid_cold_plunge`, never a fact (threshold is a documented proposal, not in the ontology).
- **Baths and hours.** English bath words use whole-word boundaries and exclude identifiers.
  Explicit hot/cold bath lists preserve 온탕 and very-hot preserves 열탕; sauna (dry+wet)
  preserves both 건식 and 습식. Maintenance windows never produce opening hours.
- **Answer hygiene.** Branches with an open `non_sauna_branch_suspect` quality issue (e.g. CrossFit
  boxes typed sauna) are excluded from Q1's candidate list and reported separately
  (`report` → `q1_excluded_branches`).
  Listing pages are not venues: search-result/OTA pages (airbnb, travelmyth — any language), localized
  "hotels with spa in …"/"vacation rentals" titles, guides, tours, race/event pages (HYROX + year,
  calendars, tickets info, results), FAQ/About/홈 site chrome and ellipsis headlines are `not_a_venue`
  (`hanset_active.venues.is_listing_title`/`is_listing_url`); the active bot closes such venues and the
  twin closes their periods, so they stop counting towards Q1 and stop drawing follow-up fetches. Hours facts flagged `maintenance_window_as_hours` never count
  towards `open_today`. A CSV row (or active-store venue) whose name/website matches
  RUNPORT/런포트/butfit is never turned into a branch (owner-excluded venue).
- **"Not confirmed" text never yields a value.** `hanset_active.extract.fields` drops any sentence
  stating the fact is unconfirmed/unlisted/미확인/확인 안 됨 etc.; tattoo maps to
  not_allowed/cover_required/conditional exactly as stated; "hot/cold baths", "one cold",
  "cold bath(s)", 냉탕 and "cold plunge" give `cold_plunge.exists=true` while "cold shower" does not;
  nothing infers `rapid_cold_plunge` as a fact unless an explicit rapid-plunge name is stated
  (a cold-bath temperature ≤15°C yields only an `unverified` review candidate).

## Official page snippets

The twin reads operator-curated `data/verified/official_snippets.jsonl` during `run` and `reextract`.
Use `--snippets PATH` on both commands to select another file. Use the exact `saunas.csv` or registered
active-store branch name. Copy up to 240 characters verbatim from its own official page and record the source URL, `checked_at`
in `YYYY-MM-DD` format, and the SHA-256 of the normalized page text. Omit phone numbers and personal
data. Do not scrape Instagram or Naver. The twin rejects URLs from these platforms and Korean news
sites. See the [verified feeds README](../../data/verified/README.md#official-page-snippets-for-the-twin)
for the input fields.

The twin groups quotes by branch and canonical page URL and uses the latest verification date for
the work item. Equivalent field values collapse within the group. Bath words from the same page
form one list with the contributing line numbers in its evidence locator.

Explicit deterministic rule matches can close required-slot placeholders with `evidence_found`.
The branch's own domain gives `fact` status. Other eligible domains give `source_claim` status.
The evidence locator records the file, line, page hash, verification date, and rule offsets. Ambiguous
matches go to review. An omitted mention gives no evidence. The twin reads the local file without
fetching pages or calling a model.

Run `reextract` after editing or removing snippets to apply the current file and close withdrawn
evidence in the history. A missing file is treated as empty.

## Re-extraction after a rule change

`change_detect`/`extract` only process *changed* items, so new rules never reach an existing DB by
themselves. After changing the deterministic rules (classifier or `fields.py`), run once:

```bash
python3 -m hanset_twin reextract [--twin-dir DIR] [--active-db PATH] [--csv PATH] [--snippets PATH]
```

It re-runs extraction for `verified_csv` work items matching the supplied current CSV, the current official snippets, and, when the active store is available, every `active_store` work item through the current relevance gate. It re-verifies the
re-derived candidates and applies them through the normal state machine: superseded open facts are
**closed** (`value_change`, or `evidence_removed` when the new rules no longer produce the value)
with `corrections` history. Historical CSV snapshots remain in the history. The extraction update is atomic and uses the current time for corrections. Repeated runs with the same inputs and rules preserve fact periods. Re-extraction requires the CSV file and takes the
same process lock as the daemon so it cannot race `run`.

The shared host policy suppresses new `ambiguous_extraction` reviews across all fields while
retaining the evidence. In the same transaction, `reextract` resolves open shared-host reviews
with `non_official_source`. It follows a day-pass amount across qualifier changes by work item,
origin reference, field, amount and source URL. It records `resolution_reason` and `resolved_at`
on resolved reviews. Unmatched and still-ambiguous reviews stay open. The result includes
`ambiguous_reviews.before_by_field`, `after_by_field` and `resolved_by_reason`.

For a comparison, use SQLite backups of both databases and matching copies of the CSV, snippets
and local HTML. Rewrite blob paths **only in the copied active database**. Check that every
input exists, resolves under a fresh isolated directory and is independent of operational files.
A missing `--active-db` path silently skips active processing. Run the command twice with all
four paths explicit. Require successful JSON each time, with `origins.active_store.items` equal
to the nonzero count of copied `active_store` work items. Check open counts before and after
each run with the query below. The second run should resolve nothing and preserve fact periods.

```sql
SELECT coalesce(json_extract(details, '$.field'), 'unknown') AS field, count(*) AS open_count
FROM review_queue
WHERE kind = 'ambiguous_extraction' AND state = 'open'
GROUP BY 1 ORDER BY 1;
```

## Purging closed branch facts

Use `purge-closed` on an existing twin database to preview deletion counts for facts closed as
`not_a_venue` or `not_applicable`. Pass one or both reasons. The JSON reports fact counts by
reason, corrections to delete, and conflicts to delete or update. Add `--apply` to carry out the purge.

```bash
python3 -m hanset_twin --twin-dir DIR purge-closed --reason not_a_venue --reason not_applicable
python3 -m hanset_twin --twin-dir DIR purge-closed --reason not_a_venue --reason not_applicable --apply
```

Both modes use `daemon.lock`. If a surviving fact points to a target via `superseded_by`, or an
open conflict, review queue entry, or quality issue references a target, the command exits with a
JSON error. Apply deletes corrections that reference targets and removes target IDs from resolved
or obsolete conflicts, deleting conflicts left empty. It restores the original fact-deletion
trigger and records the reasons and counts in `daemon_runs` in the same transaction. Branch entities
and their source records remain available for reclassification.
