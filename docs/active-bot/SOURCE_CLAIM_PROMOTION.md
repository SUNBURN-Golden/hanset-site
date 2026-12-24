# Source claims and internal facts

`hanset_active.collect` can assess stored evidence without collecting anything.
An exact approved venue source with persisted official-domain authority, or
two independent approved sources agreeing on a normalized value, can qualify
an internal fact. Automatic assessment also records independent web
corroboration as a candidate marked `확인 필요`. Unqualified source claims show
`미확인`. Full reports carry
`rights: internal_review_only` and `auto_publish_to_site: false`. Publication
requires official-source confirmation.

Assessment reads the external collector SQLite database under
`HANSET_IG_DIR`. Automatic assessment also reads the current target
inventory and ownership records under `HANSET_ACTIVE_DIR`. Explicit
`--policy` review uses the collector database and the supplied policy.
These commands run locally with no network, model, or browser work.

## Local reviewed policy

Store a JSON policy outside the checkout. Limit: 512,000 bytes and 1,000
approvals. Unknown keys, malformed records, future approval dates, private
hosts, HTTP web sources, and Instagram URLs represented as web sources fail
closed. The exact
URL, venue identity, reviewed domain boundary, origin group and approval date
must all be present. Official qualification requires the recorded authorization tuple and validation of the final URL against the approved domain.

Synthetic policy example; replace the sources only after operator review:

```json
{
  "schema_version": 1,
  "approvals": [
    {
      "venue_id": "sample",
      "venue_key": "sample",
      "source_url": "https://alpha.test/hours",
      "source_kind": "web",
      "registrable_domain": "alpha.test",
      "domain_boundary_reviewed": true,
      "document_origin_group": "alpha-original",
      "approved_at": "2026-11-09"
    },
    {
      "venue_id": "sample",
      "venue_key": "sample",
      "source_url": "https://www.instagram.com/p/SamplePost/",
      "source_kind": "instagram",
      "registrable_domain": "instagram.com",
      "domain_boundary_reviewed": true,
      "document_origin_group": "venue-original-post",
      "approved_at": "2026-11-09",
      "official_handle": "sample.venue"
    }
  ]
}
```

Standard web approval means the operator checked that the exact document is
official for that `(venue_id, venue_key)`. Set the optional `review_only`
boolean to `true` for third-party web evidence such as a public blog or a
declined brand's site. This field is available on web approvals only. For both
classes the operator confirms the venue association, the registrable boundary
and the original document's origin group. Assign the **same
origin group** to mirror copies, translations, syndication and redirect
aliases, including copies hosted on different domains. Different hashes or
different short quotes do not establish independence. The program cannot
discover unrecorded copying relationships without source access; those are
the operator's review responsibility. Do not approve uncertain relationships.

The existing domain helper covers a small suffix set. Known suffix boundaries
must match that helper. Other boundaries require the explicit
`domain_boundary_reviewed: true` attestation and a hostname suffix match.
Nested domain boundaries cannot count as independent. A policy's uncertainty
must be represented by omitting its approval, never by guessing a boundary.
Duplicate canonical URL approvals are ambiguous and cannot vote, even when
their fields match. Removing an approval revokes it on the next assessment.
Approval records do not rewrite claim provenance or grant collection access.

Instagram is the explicit local-intake exception to the HTTP denial rule;
post/profile/reel URLs use the existing strict canonicalizer. `official_handle`
is mandatory and must be operator-attested: existing claim rows do not retain
the batch account handle, and post URLs cannot establish account ownership.
No account lookup occurs. An agreement pair must include a web source.

## Eligibility and comparison

Claims require `source_claim`, internal rights, resolved venue identity,
model-confirmed evidence, and the channel's existing provenance tuple.
Explicit policy review requires exact approval. Automatic assessment permits
unapproved web evidence to corroborate a value. Instagram always requires
exact approval and handle attestation.

| Channel | Origin / role / verbatim |
| --- | --- |
| Web | `web_verbatim / page_span / 1` |
| Instagram operator summary | `operator_summary / summary_span / 0` |
| Legacy NULL provenance | Reportable, ineligible |

At least one source in an agreeing pair must be web evidence. The assessor
compares both requested and final URL identities, their registrable domains,
reviewed document origins, and recorded ownership. Overlapping identities,
equal or nested domains, shared document origin or ownership, and matching
nonempty content hashes veto a pair. Manual and recorded first-party domains
for the same resolved venue count as one owner, including the hostname of a
stored HTTP venue website. Closing a venue preserves these ownership links
for independence checks, including first-party URLs from the current frozen
seed and official promoted sources explicitly matched to the venue. The
links can veto agreement and confer neither fetch grants nor source
approvals. Requested and final web evidence URLs require HTTPS. Shared domains
can also link properties across venue records. Naver domains are treated as
one publisher.
Review is required for domain boundaries outside the collector's known suffix
set. Each endpoint uses its own exact approval when available. Otherwise the
assessor checks the venue's reviewed domains against that endpoint and its
recorded ownership aliases. Multiple inferred origins for one endpoint produce
`source_origin_ambiguous`, including conflicting origins recorded for the same
reviewed URL elsewhere on the domain. Inferred origins affect pair comparison only.
Unrecorded copying or translation remains an operator review question.

The `source-claim-v2` normalizer never changes `claims.value_json`:

| Field | Comparison |
| --- | --- |
| `hours` | Valid padded times, whitespace and range separator normalization; preserve exact scope/facility qualifiers. Overnight ranges are allowed. Equal endpoints, including midnight-to-midnight, are ambiguous; only explicit `24_hours` represents all-day hours. |
| `price_day_pass` | Integer won in the established structured shape, or explicit `KRW`/`원` strings with valid grouping; preserve ticket, scope, audience, duration, and facility. Bare legacy strings and non-KRW currency are unsupported. |
| Policy enums / rapid plunge | Valid enum strings / strict boolean. |
| Drop-in, parking, showers | Explicit Boolean availability. A quoted price alone does not establish availability. |
| Temperatures | Finite typed number or ordered two-number range; no inferred equivalence between scalar and range. |
| Bath composition | Nonempty string list, compared as a sorted set. |
| Closures | Bounded nonempty text, exact equality; no semantic inference. |

Missing qualifiers remain absent, not wildcards or inferred defaults.
Adult/child, weekday/weekend, pool/sauna and different durations stay separate.
Unsupported/ambiguous values stay visible with a diagnostic and cannot vote.
Raw values and normalized values/qualifiers appear together in the report.

## Candidates, conflicts and observation dates

Additive `fact_candidates` and `fact_candidate_claims` tables store deterministic
candidate identities and append-only evidence links. IDs hash venue identity,
field, qualifiers, normalized value and normalizer version. Every candidate
retains constant internal rights and `status=fact_candidate`. Existing IDs
remain stable for previously supported field shapes.

`facts` exposes currently qualified records with `status=fact`. The candidate
assessment persists `qualification_basis` and `current_supporting_claim_ids`.
Historical evidence links remain append-only.

| Qualification basis | Required evidence |
| --- | --- |
| `official` | An eligible first-party claim, exact reviewed approval, matching venue, and the persisted requested and final URL authorization tuple with a final URL on the approved domain. |
| `independent_agreement` | Two eligible, independently reviewed sources that agree on the entity, field, exact qualifiers, and normalized value. Review-only web sources may qualify through this basis. |

| Review state | Meaning |
| --- | --- |
| `awaiting_review` | Qualifying evidence with no comparable disagreement. |
| `needs_confirmation` | An independent pair supports the value without qualifying it, or qualifying evidence has a comparable disagreement. Show `확인 필요` in either case. |
| `evidence_hold` | A stored candidate has lost sufficient supporting evidence. It retains its historical links and shows any remaining conflict as `확인 필요`. |

All normalizable retained claims participate in disagreements, including NULL
provenance and revisions of one page. Eligibility is displayed per claim.
Two votes for A plus a claim for B keep the A candidate blocked for
confirmation; two independent pairs supporting A and B keep both candidates
in the same conflict group. No claim or candidate is deleted, no current value
is selected, and no conflict is automatically resolved. Invalid values remain
diagnostic evidence rather than being assigned an invented comparison group.

Conflict `newest_claim_ids` and per-claim `is_newest` use the stored `seen_at`
as a timezone-aware instant. All observations tied at the latest instant are
marked. Observations with missing, invalid or timezone-naive `seen_at` stay
unranked. The checked date and freshness can use a later `confirmed_at` from
model reconciliation. Evidence older than 90 days shows `오래됨`. Freshness
and recency do not grant authority or resolve conflicts.

## Commands and persistence

Use disposable external paths for inspection and fixtures:

```bash
HANSET_IG_DIR=/tmp/hanset-review-fixture \
  python3 -m hanset_active collect promote \
  --policy /tmp/hanset-review-policy.json --dry-run

HANSET_IG_DIR=/tmp/hanset-review-fixture \
  python3 -m hanset_active collect promote \
  --policy /tmp/hanset-review-policy.json

HANSET_IG_DIR=/tmp/hanset-review-fixture \
  python3 -m hanset_active collect report \
  --policy /tmp/hanset-review-policy.json
```

`report` and `promote --dry-run` assess a committed SQLite snapshot in memory.
They leave missing state and older schemas untouched. The default report
uses automatic assessment. If current authorization is unavailable, the
report shows claims, conflicts, and a fixed diagnostic while withholding
candidate and fact projections. Invalid policy returns a fixed error. The output includes
`claims` and `conflicts`, and adds `facts`, `fact_candidates`, normalized evidence,
independence rationales, diagnostic counts and policy/assessment fingerprints.
Candidate digests exclude unrelated approvals and time-dependent freshness labels. Reports
can include newly qualifying proposed candidates before any write. In
read-only assessment, created/changed timestamps describe the previously
persisted row. Promotion returns the saved timestamps. Offline review also
ignores unrelated model-selection configuration.

Default manual and scheduled web runs reassess all current claims at completion,
including partial and already-complete runs. This recovers claims committed by
an earlier interrupted run. The assessment checks stored official bindings
against current default target authorization. Ad hoc `--targets` runs skip
automatic assessment and can use explicit offline review.

Automatic assessment and daily metrics use `HANSET_COLLECT_PROMOTION_POLICY`
when set, or `HANSET_IG_DIR/promotion_policy.json` by default. A missing
default policy allows assessment with empty approvals and adds the warning
`promotion_policy_absent` to web and scheduled status. Invalid policy,
including a missing configured override, returns `promotion_policy_invalid`.
Assessment defers with `promotion_authorization_unavailable` when the current
target inventory cannot be assembled. An independently supported pending
candidate has no qualification basis or current fact-support IDs. Daily
metrics count persisted candidates, including holds, in `fact_candidates_total`.
`facts_total` counts currently qualified internal facts. `claims_assessed_total`
counts current claim rows checked, `claims_eligible_total` counts those that pass
eligibility, and `new_candidates_if_promoted` counts proposed IDs absent from
storage. These are point-in-time counts from the same `ig/collector.sqlite3`
snapshot saved before the 23:30 KST cutoff, using the current venue inventory
from `active/active.sqlite3`. Active field confirmations are repeat observations
of an active field version and belong to `active/active.sqlite3`.

Web promotion, default reports, backfill and daily metrics reconcile collection
grants against the current inventory in an in-memory copy before assessing
claims. When stored evidence exists and authorization is unavailable, daily
metrics defer the observation and retain the last valid counts.

Draft an operator policy from the complete local first-party inventory:

```bash
python3 -m hanset_active collect policy propose --out /tmp/hanset-policy-draft.json
```

The offline proposer writes a private `0600` draft at a new external path
when it finds eligible URLs or reportable exclusions. It refuses live policy
paths, aliases, symlinks and existing files. Size limits cover the entire draft.
A review-only draft has empty `approvals` and skipped rows in `reviews`.
Empty, discovery-only, unregistered, unsafe or ambiguous inventories create
no file. Ordinary ownership failures and public facilities lacking a matching
path or current direct evidence also produce no rows.

Each proposed review references an exact version-one approval by zero-based
index. Skips have a null index. See [review reasons and precedence](POLICY_AUDIT.md).
The loader rejects drafts even after dates are filled. An authorized operator
must separately verify ownership, domain boundaries, document origins and
evidence, then install a reviewed policy without draft metadata. Until then
`promotion_policy_absent` can persist. Proposing never grants approval.

Estimate the effect of automatic promotion on the current committed claims:

```bash
python3 -m hanset_active collect backfill --dry-run
```

Backfill reads separate committed snapshots of `collector.sqlite3` and
`active.sqlite3` in memory, including committed WAL frames. It reconciles
default web grants in memory against the current inventory and cached search
leads. It prints counts for claims, new and changed candidates, resulting
candidate total, conflicts, qualified internal facts, and exclusions. A missing
collector database yields zero counts. If authorization is unavailable, the
command returns the diagnostic without an estimate.

Daily `promotion_by_field` and dry-run `by_field` include zero-input fields.
The inventory covers `hours`, `price_day_pass`, `closures` (including Sunday
closures), `rapid_cold_plunge`, `drop_in_available`, `sauna_temp_c`,
`cold_bath_temp_c`, `tattoo_policy`, `foreigner_policy`, `bath_composition`,
`parking` and `showers`. Historical fields appear under `other` only for
reporting. Evidence matching still uses the original field names.

For each field, `claims_assessed` counts rows and `claims_eligible` counts rows
passing all checks. A row can contribute to several `claim_exclusions`, such as
`model_confirmation_required` and `source_binding_changed`. Reason maps omit
zero counts. An empty map means no occurrences.

`qualifier_groups_assessed` counts groups of current normalizable evidence
sharing a venue, field and normalized qualifiers. Multiple values within one
group add one to `conflict_groups`. Each distinct normalized value contributes
one to `value_groups_assessed`. The `value_group_reasons` map describes evidence
volume with `no_eligible_claims` and `one_eligible_claim`. A single qualifying
official claim produces a candidate and contributes to the latter volume count.

`value_groups_without_official_source` measures gaps in reviewed official
coverage. Independent agreement can still produce a proposal. The dry-run
warning `promotion_policy_absent` sets the corresponding daily flag to 1 and
means the default policy cannot supply official approvals.

`value_groups_without_candidate` counts groups without a current proposal.
Each has exactly one entry in `value_group_rejections` based on eligible
claim count — `no_eligible_claims` for zero, `one_eligible_claim` for one or
`no_independent_pair` for two or more. A proposed candidate still counts
when in conflict or awaiting confirmation. A stored hold alone cannot satisfy
the group. Dry-run `new_candidates` corresponds to daily
`new_candidates_if_promoted`.

`pairs_assessed` counts eligible pairs within each value group. Each pair adds
one to either `independent_pairs` or `pairs_rejected`. A rejected pair can
contribute several `pair_vetoes` — `no_web_source`, `shared_endpoint`,
`shared_owner`, `shared_document_origin`, `overlapping_domain` or
`same_content_hash`.

The dry run sums positive counts across fields by stage and reason.
`top_rejection_reasons` lists up to ten entries by descending count, then
ascending reason code and stage. The stages are `claim` for `claim_exclusions`,
`value_group` for `value_group_rejections` and `pair` for `pair_vetoes`.
A successful group contributes no group rejection. Its excluded claims and
vetoed pairs still count at their respective stages. The field maps retain all
reasons. [Operator interpretation](RUNBOOK.md#cron)

Both write paths hold the existing collector `daemon.lock` and assess and
persist candidates and links in one SQLite write transaction. A failed write
reports `promotion_write_failed` in web status and rolls back candidate changes.
Committed claims and the publication handoff proceed independently. An identical
rerun leaves IDs, counts and change timestamps unchanged. New corroboration
appends links. Loss of sufficient support puts a retained candidate on hold. Migration alone generates
no candidate and does not rewrite claim evidence or infer legacy official
authority. The trigger still rejects new NULL provenance inserts while existing
NULL rows remain untouched.

Daemon validation uses synthetic temporary databases only:

```bash
python3 -m pytest tests/active_bot tests/twin -q
python3 -m unittest discover -s tests -p 'test_*.py'
node --test tools/chrome-clipper/tests/*.test.mjs
python3 site/build_site.py --release
```

Record release page counts and `leak check OK` in validation results. No browser
code changes are involved. Never run these commands against the operations DB.
