# Active collector operations

Run from the checkout with Python 3.11 or later. Dependencies are requests,
beautifulsoup4, lxml, Pillow, and pytest for tests. Install `pdftotext` and
`tesseract` with English/Korean language data for attachment extraction.
Playwright is optional and imported only for a permitted empty app shell.
No model, credential, or authenticated session is needed for normal collection.

## Data directory

Set `HANSET_ACTIVE_DIR` to an external directory writable by the collector.
The default is `/workspace/hanset-data/active/`. SQLite (`active.sqlite3`),
sanitized raw text (`raw/`), lock files, and cron logs (`logs/`) live there.
A path inside the checkout, including a symlink into it, is rejected. Back up
SQLite with SQLite's backup API, together with `raw/`; do not copy a live WAL
file independently. No collected data is published to the service site.

`hanset_active init` is the explicit bootstrap for `active.sqlite3`.
Manual web targets can run during an authorization database outage. The web
collector uses `collect-fetch.sqlite3` for fallback request audits and shared
host policy, and `collect-leases.sqlite3` for its run lease. Scheduled active
and seed jobs defer until the authorization snapshot can be read.

## Commands

```sh
export HANSET_ACTIVE_DIR=/workspace/hanset-data/active
python3 -m hanset_active init
python3 -m hanset_active seed --csv /external/seeds/saunas.csv --csv /external/seeds/boxes.csv
python3 -m hanset_active run --max-minutes 25 --max-requests 100
python3 -m hanset_active status
python3 -m hanset_active report --json
python3 -m hanset_active gaps --venue 'Example Sauna'
python3 -m hanset_active tasks
python3 -m hanset_active failures
python3 -m hanset_active export-service-data --out /external/active-export
python3 -m hanset_active ig-stub-check
```

The seed freezes known identity; repeating it does not update that snapshot.
`seed --refreeze` explicitly creates a new snapshot. `--approved-sources PATH`
can select an optional approved-origin input. Without `--csv`, seed reads the
checkout's root seed files if present. Those inputs are read-only.

A smaller discovery profile can be selected with global `--profile PATH`
(before the subcommand). `--data-dir PATH` overrides the environment similarly.
`run --classes backfill,discover,freshness` selects queue classes.
`run --dry-run` lists eligible queued work without fetching or bootstrapping.
Run limits can lower consumption; persisted daily caps remain enforced.

## Cron

Run these from the production checkout after merge. Use the operations
account that owns the collector crontab.

If the seed schedule is missing, register it once with the seed-only installer.
It works before publication readiness and reconciles only the tagged seed job
at :15 in odd-numbered KST hours. The preview checks the timezone of that entry.

```sh
scripts/install_collect_crons.sh --seed-only --dry-run
scripts/install_collect_crons.sh --seed-only
```

Use the full installer after the release consumer passes its readiness check.

```sh
scripts/install_collect_crons.sh --dry-run
scripts/install_collect_crons.sh
scripts/install_collect_crons.sh --uninstall --dry-run
scripts/install_collect_crons.sh --uninstall
```

The installer manages the jobs with the trailing `# hanset-collx` marker.
It adds seed discovery and wide collection at 01:15, 03:15, and every two
hours through 23:15 KST. The watchdog runs every 15 minutes. Keep the
existing 04:15 web collection, hourly :35 active, hourly :50 twin, and
hourly :05 Linux crawler entries. The installer preserves timezone
assignments and checks the daemon's timezone and the effective timezone
of the managed entries. If the daemon environment is unreadable, use
`HANSET_CRON_TIMEZONE=Asia/Seoul` only after independently verifying the
daemon's schedule timezone. Dry-run redacts removed command text and
reports unmet prerequisites without writing the table.

Operations confirms the actual release consumer with a non-publishing
contract check before enabling the wide schedule. The versioned readiness
file and the request and receipt formats are in the
[publication handoff runbook](COLLECTOR.md#operations-publication-handoff).
Without readiness, the full installer leaves the crontab intact and the
watchdog skips wide collection. The 04:15 entry keeps its default behavior. Operations
can enable publication there with `--daily-publish` on both the dry run and
install.

The supervisor writes the scheduled KST slot to
`/workspace/hanset-data/stamps/<job>.attempt` immediately before launching
each ordinary or catch-up payload. It records successful completion time
in `<job>.ok`. A launch error, payload failure, or kill after the attempt
write spends the slot. The next ordinary retry is at 04:15 the next day for
daily collection, at the next scheduled slot for wide collection, and at
the next hourly slot for active. Publication recovery uses the wide or
opted-in daily checkpoint independently of the attempt stamp. Contention and deferrals
before dispatch leave the slot eligible.

The scheduler checks each job's latest slot, including across midnight,
once the slot is more than ten minutes old. Shared collector catch-ups run
oldest eligible slot first. Seed discovery and twin proceed independently.
Ordinary active can yield to an unaccounted shared peer slot only when some
declared job already has an `.ok` or `.attempt` stamp. The peer slot must
fall after the previous active slot and at or before the current one. Each
peer slot can therefore delay ordinary active by at most one hourly run.
Catch-up active can still wait behind an oldest peer that cannot launch.
Wrapper logs remain in each job's external `logs/` directory.
Seed discovery arguments select a manual run, including `--max-calls 0`.
Desktop ingest uses the existing manual wrapper mode.

### Managed site publication

Run publication commands as the operations account in `/workspace/hanset-site`.
The one-time readiness check takes the exact static directory preserved from
the last successful upload. Use that artifact from the release record or
operations' release storage.

```sh
cd /workspace/hanset-site
scripts/auto_publish.sh --check-readiness --deployed-artifact "$CONFIRMED_RELEASE_DIR"
scripts/install_collect_crons.sh --dry-run
scripts/install_collect_crons.sh
```

Readiness deliberately exercises Outbox verification, artifact tampering,
projection, rule-only evidence, WAL backup retention and receipt accounting
in private temporary state. It records the confirmed baseline and writes
`publication/v1/readiness.json` under `/workspace/hanset-data`. A failed
re-check invalidates readiness and retains the prior baseline. Operations
can pass `--rebaseline-baseline` with a newly confirmed artifact after a
manual release.

#### External operations prerequisites

- Supply `$HANSET_IG_DIR/site_slug_map.json` with exact
  `venue_id -> {venue_key, site_slug}` identities. A mapped slug must identify
  one venue.
- Supply `$HANSET_DATA_DIR/publication/v1/consent.json` with
  `schema_version: 1` and a `venues` array. Each record needs `venue_id`,
  `venue_key`, `slugs`, `names`, `aliases`, `official_urls`, `decision`
  (`allowed` or `declined`) and ISO `decided_on`. Include the
  `runport-mapo` refusal dated 2026-10-19.
- Register `/workspace/fitness-hub/ops/deploy.sh` by writing
  `hanset-release-v1` to its sibling `deploy.sh.hanset-contract` once the
  script implements the contract below. `HANSET_DEPLOY_CMD` can point to an
  absolute executable path using the same marker convention.
- Route manual releases through the external
  `/workspace/fitness-hub/ops/deploy_locked.sh` launcher. It takes the same
  exclusive, nonblocking `$HANSET_DATA_DIR/publish/deploy.lock` and passes
  its open descriptor to the release command. `HANSET_DEPLOY_LAUNCHER`
  overrides the path checked during readiness.

The external deploy script must use `HANSET_SITE_ROOT` as the checkout and
`HANSET_RELEASE_PYTHON` as the Python executable when supplied. The managed
checkout is a private snapshot of the tracked files. Call
`scripts/release_contract.py` from that checkout with the selected Python:

1. Run `check-lock` before any release work. Keep the descriptor in
   `HANSET_PUBLISH_LOCK_FD` open in the child, with its path in
   `HANSET_PUBLISH_LOCK_FILE`.
2. Run the external script's pytest gate under an allowlisted environment
   with provider credentials, all `HANSET_PUBLISH_*` variables and
   `HANSET_RELEASE_DATE` removed.
3. Rebuild with `--release` into `site/dist` and run the existing leak
   check. Preserve `HANSET_RELEASE_DATE` for the final build so the calendar
   and fonts match the staged artifact.
4. For a managed release, run `started "$DIST"` immediately before the
   existing upload. It verifies the exact artifact against
   `HANSET_PUBLISH_EXPECTED` and records that upload may now start. Only
   after a successful upload run `confirmed`. These two actions also use
   `HANSET_PUBLISH_RELEASE_ID`, `HANSET_PUBLISH_UPLOAD_STARTED`, and
   `HANSET_PUBLISH_RECEIPT`. A failed contract command must abort the release.

The external command starts with a clean environment and temporary home.
Its own operations credential configuration supplies upload access. Keep
credentials out of command arguments, receipts and logs. The external scripts
and marker are maintained by operations outside this repository.

#### State and recovery

- `scripts/auto_publish.sh --drain` processes pending requests together.
  `--request <request_id>` processes one request. `--status` reports
  readiness, baseline and pending status. Collection can succeed even when
  publication fails.
- Before apply, the publisher takes SQLite backups under collector locks and
  verifies each copy. `$HANSET_DATA_DIR/backups/` retains the newest 14
  verified sets. The publisher reads databases without migrating data.
- Read KST gate outcomes in `$HANSET_DATA_DIR/publish/publish.log`.
  The Outbox stores request receipts and the change ledger. The live release
  baseline points to the confirmed artifact manifest and input hash.
  Unchanged applied data skips build, tests and deployment.
- `scripts/auto_publish.sh --recover` finishes an interruption with a
  durable confirmation or records a failure before upload. With only an
  upload-started marker, use `--reconcile-live "$LIVE_ARTIFACT_DIR"` after
  obtaining an exact retained copy of the served artifact from operations.
  The comparison must uniquely identify the candidate or previous artifact.
- A confirmed release with interrupted checkout write-back blocks further
  publication until `scripts/auto_publish.sh --reconcile-checkout` completes.
  It applies changes only when the files match the recorded before or
  after hashes. Review and resolve conflicting human edits before retrying.

#### Publish instrumentation

Every publish decision appends one line to `$HANSET_DATA_DIR/publish/runs.jsonl`
(`schema_version: 1`). The line records the disposition (`deployed`,
`no_change` with `reason` `input_unchanged` or `no_candidates`,
`already_running`, `gate_failed`, `upload_failed`, `publication_revoked`,
`confirmed_recovery_required`, `upload_uncertain`), the release/attempt/snapshot
identities, the applied data hash, the KST date, the interpreter version, the
per-stage status and elapsed times (`build`, `pytest` with scope/counts, `seal`,
`upload` with `marker`/`retries`, and a `wait` decomposition of hold timers),
and an advisory `date_effects` object. No raw build/pytest output, command
lines, credentials, or volatile `stage-*` paths are stored. Inspect it with:

```sh
tail -n 5 /workspace/hanset-data/publish/runs.jsonl
python3 -m hanset_active collect health --json   # deployments.recent_runs / runs_summary
```

`runs_summary` aggregates counts by disposition, `lock_contention_count` (the
number of `already_running` records plus their timestamps), `pytest_repo_calls`
(the publisher's single full-suite gate) and `pytest_external_calls` (what the
external deploy script reported), and per-stage elapsed lists so operations can
compute medians over five or more runs. `pytest_scope_match` is `true` only when
a record's `pytest.scope` equals the external report's `pytest.scope` exactly
and both interpreters report an equal Python version; anything missing or
different is `false`, so different verification sets are never classified as
duplicates.

The external deploy script may report its own work through the optional
`report` contract action. It stages a bounded private JSON file and runs
`python scripts/release_contract.py report <tmpfile>`; the action validates the
report against the release binding and writes it to `HANSET_PUBLISH_REPORT`.
The report's `pytest.scope` is `"tests"` only when it re-ran the full repository
`tests/` suite; a subset string is never equal to `"tests"`. Keep credentials,
raw output, and command lines out of the report.

`applied_data_sha256` hashes content only, not the date. Closed-days
deactivation, the closed-month rollover, season expiry, and the 90-day
"오래됨" badge can change public output without an input-hash change. Read
`date_effects` on `no_change` records to see these date-only flips. `season_*`
is `null`/`false` on build-less paths; when a season-only rebuild is suspected,
run a dry build (no deploy) and read its `EFFECTIVE-SCHEDULE` lines:

```sh
out=$(mktemp -d)
python3 site/build_site.py --release --out "$out"
```

The publisher never rebuilds for date-only changes on its own.

The publisher never blocks on the nonblocking publish lock. Lock wait is
measured as contention events plus hold durations: effective wait ≈ (number of
`already_running` records in a window) × (median `wait.lock_hold_ms` of
successful runs). Both halves are available in `runs_summary`.

### Daily collector metrics

```sh
tail -n 1 /workspace/hanset-data/metrics/collect-daily.jsonl
```

Each line represents one KST date and closes at 23:30. The watchdog and
scheduled jobs save inventory and shared Tavily usage observations while the
box is awake. The report uses the latest pre-cutoff observation and counts
events from midnight up to, but excluding, the cutoff.

| Counter | Meaning |
| --- | --- |
| `seeds_new` | Distinct continuous-discovery candidate IDs first seen in the reporting window |
| `seeds_total` | All persisted continuous-discovery candidate IDs across all statuses |
| `seed_domains_total`, `seed_venues_total` | Domain and venue rows belonging to the current `seed_freeze` cursor |
| `seed_tavily_calls` | Seed-tagged Tavily API dispatches in the window |
| `tavily_used` | Shared Tavily usage across consumers at the saved observation |
| `fact_candidates_total` | Persisted candidate rows in `ig/collector.sqlite3`, including holds and conflicts |
| `facts_total` | Internal facts from the reconciled `ig/collector.sqlite3` snapshot that qualify under reviewed policy and current authorization |
| `claims_assessed_total` | Current claim rows assessed from that snapshot |
| `claims_eligible_total` | Assessed claims that passed the eligibility checks |
| `new_candidates_if_promoted` | Proposed candidate IDs absent from that snapshot’s persisted rows |
| `promotion_policy_absent` | 1 when the default promotion policy is missing, otherwise 0 |
| `promotion_by_field` | Counts of claims, groups, pairs and rejection reasons for each field |
| `unverified_total` | Current source claims from that snapshot outside the qualified facts’ supporting evidence |
| `targets` | Distinct enabled venue identities |
| `pages_fetched` | Completed, successful, nonempty body transfers |
| `claims_new` | Distinct claims counted by receipt creation time |
| `reconfirm_attempted` | Rule claim attempts finalized in the reporting window |
| `reconfirm_confirmed` | Attempts with an exact grounded model match |
| `reconfirm_mismatch` | Attempts with a different grounded value for the field |
| `reconfirm_failed_by_reason` | Counts of other failed attempts by fixed reason code |
| `provider_calls` | Model dispatches by provider. The `glm` field appears only on days with GLM dispatches. |
| `deploys`, `deploy_failures` | Distinct successful or failed attempts completed and durably recorded before cutoff |

New lines also group these signals into four objects. A count of zero means
zero recorded items. A nullable field is `null` when evidence is unavailable.

| Object | Fields |
| --- | --- |
| `collection` | Daily `pages` counts completed successful nonempty body transfers across both audit logs. Daily `claims_new` counts distinct claims by receipt creation. Inventory `unverified_total` can carry forward. |
| `promotion` | `eligible` counts eligible claims, `candidates` counts stored candidates including holds and conflicts, `new_candidates_if_promoted` counts proposed new IDs, and `facts` counts qualified facts. |
| `promotion` | `policy_status` is `promotion_policy_absent` for a missing default, `promotion_policy_invalid` for an unreadable or invalid registry or missing override, and `ok` for a valid registry. `approved_url_count` counts distinct canonical URLs in validated approvals (zero for absent or empty, `null` for invalid). This count alone establishes no claim authorization. Invalid policy grants no approvals in the diagnostic assessment. |
| `publish_deploy` | `last_auto_publish_result` is the latest known `deployed`, `no_change`, `failed` or observed `pending`. `last_auto_publish_at` is the KST event time. For `pending` it records when waiting was observed. Upload start time is unknown. A terminal outcome may predate the reporting day. Receipts must be completed and recorded before cutoff. |
| `publish_deploy` | `last_successful_release_id` and `release_source` require a validated upload pointer (`last_uploaded`) or verified deployment pointer and manifest (`managed_release`). `site_output_changed` compares confirmed file names and bytes with the immediately preceding KST date, independent of release ID and append order. |
| `model_usage` | `deepseek_calls` counts DeepSeek dispatches including balance probes. `quota_stops` counts DeepSeek, GLM and Codex insufficient-balance and rate-limit outcomes by dispatch time. Cached holds that prevent dispatch leave no usage row and cannot be counted. |

For temporary Codex-only collection, set `HANSET_COLLECT_MODEL_ONLY=codex`
in the private collector environment. Restore the previous value to roll back.
Ranking, extraction, reconfirmation and Instagram summaries use only
`/home/box/.local/bin/codex` version `0.180.0` exactly, with `gpt-6.3-astra` and `medium`.
Each launch must pass the tool-free loopback check. A missing or disabled CLI,
failed check or timeout stops model dispatch. Frozen plans retain their original
model. Check `collect health --json` for `model_only=codex` and the Astra-only
`latest_100`. New usage rows have `provider=codex` and `model=gpt-6.3-astra-medium`.
The window also counts historical `gpt-6.3-astra-xhigh` completions under their original ID.
Daily Codex totals include historical `sol62-high` rows.

Calls run serially with a 120-second inference timeout. New work stops after
24 calls or 18 minutes per run, including web preparation and crawling.
If a mandatory news-host wait would reach the deadline, the fetcher defers
the request through the existing `active_body_cap` stop. A `partial` result,
including `model_budget_exhausted`, spends the scheduled attempt without a
success stamp or publication handoff. Unfinished pages remain eligible for
the next run. Buffered pages use the extraction retry queue and may retain
rules-only evidence. Reconfirmation stops reserving claims and failed
Instagram batches stay in the inbox.
Provider usage and rate limits stop the run and hold Codex for six hours.

Before extraction, Astra checks how many batches the page needs on its own.
Pages requiring more than six stay pending with `model_input_limit` and use
no extraction calls. Other URLs can proceed. A later run can extract the page
if it shrinks or the operator switches back to the previous mode.

After selecting GLM, run `python3 -m hanset_active collect health --json`
with the same environment as the scheduled collector. Check that `model_only`
is `glm` and `deepseek_only` is false. In `databases.runtime`, `glm` reports
`unknown`, `healthy`, `held` or `recheck_due`, and `latest_100` summarizes
GLM completions. The separate `deepseek` status can remain held. This check
reads recorded observations without contacting a provider. In the first
scheduled run's usage export, expect `glm-5.3-flash` completions and no
DeepSeek probes or other provider calls. GLM quota stops can occur with
zero `deepseek_calls`.

### Strict scheduled-provider verification

`HANSET_COLLECT_MODEL_ONLY` silently maps any unrecognized value — including
a typo such as `glmm` — to `deepseek`. To hold model work on a mismatch
instead, set `HANSET_COLLECT_STRICT_PROVIDER` to the exact expected provider
(`deepseek`, `qwen`, `glm` or `codex`) in the same private environment. When
the configured `model_only` differs from the strict value, every model call
stops with `model_provider_mismatch` before dispatch: no cost, no usage row,
no provider-health write. Normal rules-only collection and retry scheduling
still proceed; the public result carries a top-level `provider_mismatch`.
Unset/empty keeps the current fallback behavior byte-identical.

`collect health --json` reports `databases.runtime.provider_expected`,
`provider_mismatch` and `ledger_model_ok`. For GLM, `ledger_model_ok` is
`true` only when the recorded completion models are exactly `glm-5.3-flash`,
`false` when any unexpected model is recorded, and `null` when no completion
has been recorded. These fields read the ledger without contacting a provider.

### Cohort accounting

The scheduled `reconfirm` summary also reports per-run cohort accounting. The
mutually-exclusive end-state partition `cohort_confirmed`, `cohort_replaced`,
`cohort_quarantined`, `cohort_held`, `cohort_unprocessed` and
`cohort_unconfirmed` sums to `cohort_initial` (the starting unconfirmed rules
cohort), and `cohort_remaining` equals the quarantined, held, unprocessed and
unconfirmed tail. Activity identity is separate:
`cohort_attempted == cohort_confirmed_attempts + cohort_mismatch +
Σ cohort_failed_by_reason`, with `cohort_confirmed_attempts` bounded by
`cohort_confirmed + cohort_replaced` (a claim confirmed this run can be
superseded before the run ends). `cohort_attribution` classifies every cohort
claim into `authorization`, `model`, `source`, `publication` or `unknown` and
also sums to `cohort_initial`; an `unprocessed` claim is attributed to `source`
only when it was never attempted and never selected this run, otherwise to
`model`. `rules_backlog` and `rules_backlog_legacy` remain separate and are
never summed into these counts. When processable claims remain but zero
attempts are recorded outside a model/config hold (quota, model holds,
disabled or single-provider), the summary sets `reconfirm_starved` with the
fixed reason `selected_unprocessed`; the detailed zero-attempt cause is always
carried by `cohort_attribution`. A `source_changed` quarantine is attributed to
`source`, matching the policy-audit backlog classification.

Scheduled runs set a soft deadline so that new long completions are held with
`model_budget_exhausted` near the 25-minute supervisor limit; existing leases
and checkpoints are recovered by the next run. The first operational
verification after a provider switch is limited to two normal cycles and only
observes these counters — it never auto-switches providers or auto-publishes.

On a fully missed date, legacy inventory carries forward while all new
promotion fields and release identity are unknown. Waiting is never carried
forward or reconstructed from current files. A missing observation or
fingerprint breaks the daily comparison. The next confirmed fingerprint
establishes a fresh baseline and reports `site_output_changed` as `null`.

On wake, metrics closes earlier dates from saved aggregates before sampling
today. A full date asleep carries forward inventory totals and counts its
own timestamped events. A missing Tavily bucket is zero. A nonzero bucket
without a pre-cutoff observation leaves that date retryable. Unreadable
state can delay an affected date while later dates close independently.
A recovered older date may appear last in the file. Historical observations
close using the fields they recorded, and pending appends in any supported
format recover in place, including partial writes. Legacy lines omit
`seed_tavily_calls`. Later formats added seed usage, promotion diagnostics
and reconfirmation outcomes in turn. Each emitted line stays byte-identical on subsequent
runs. Dates before metrics initialization are outside the report.

The scheduled result includes a `reconfirm` summary with these four counters
and a `stop` code. Confirmed, mismatched and all failed counts sum to
attempted. Daily reports use completion time through the usual 23:30 KST
cutoff. Historical daily lines remain valid. No run or daily reservation
budget applies. A reconciliation does not add to `claims_new`. Provider usage
and costs still come from `model_usage`.

Read `stop=empty` as traversal of the selected workset. Other phase stops are
`disabled`, `single_provider_required`, `quota`, `model_unavailable`, `model_budget_exhausted`,
`active_body_cap` and `proxy_unavailable`. Daily and wide jobs retain the
25-minute supervisor timeout. Exit 124 reports `collection_timeout` without
a success stamp. A killed payload may have no final summary. Check the
attempt ledger and `rules_backlog.reserved` before retrying. Finalized
batches persist, and the next pass recovers expired 30-minute leases.

For an authorized cycle, capture `collect policy audit --dry-run` and
`collect policy diagnose --dry-run` immediately before and after collection.
Compare `rules_backlog` and `rules_backlog_legacy` separately. The scheduled
summary tracks the starting claim IDs privately. Compare `cohort_size`,
`cohort_confirmed`, `cohort_remaining` and `incoming_unconfirmed`.
Superseded claims leave the outstanding population without a confirmation.
`selected` and `never_attempted` describe the initial workset. Check
`bindings_restored`, `bindings_rejected`, the `approved_*` counts and
`changed_destination`, `changed_content`, `changed_fragment` (per historical
receipt and rules input). An increased immediate queue can reflect improved
classification. Check current official evidence and provider costs separately.
Collection does not publish candidates.

| Outcome | Next opportunity |
| --- | --- |
| `quota`, `model_unavailable` | Next invocation subject to provider health. The phase stops immediately. |
| `parse_error`, `grounding_rejected` | Existing invalid-output or grounding delay sequence, then quarantine for this evidence version |
| `value_mismatch` | Seven days for the same claim. Counted only under mismatch. |
| `not_found` | 48 hours |
| `source_unavailable` | 24 hours or later if a block or hold remains active |
| `source_changed` | Ordinary collection can extract the new version. The old claim stays unconfirmed. |
| `interrupted` | After the reservation expires |

The promotion counters come from the same reconciled collector snapshot at the
saved pre-cutoff observation. Assessment uses the current active venue inventory
and authorization. If assessment is unavailable, metrics retains the last valid
observation. A positive `new_candidates_if_promoted` shows proposals awaiting
persistence by a default web run. For a current breakdown of claim exclusions,
eligible value groups and independence vetoes, run
`python3 -m hanset_active collect backfill --dry-run`.
[How to read the dry run](SOURCE_CLAIM_PROMOTION.md#commands-and-persistence)

Use this table for the saved daily observation or the current dry run. Field
counts appear in `promotion_by_field` and `by_field`, respectively.

| Observed diagnostic | Interpretation |
| --- | --- |
| `claims_assessed == 0` | No input was assessed for this field. |
| `claims_assessed > 0`, `claims_eligible == 0` | Every assessed claim failed eligibility. Inspect `claim_exclusions`. |
| `value_group_rejections.no_eligible_claims > 0` | Normalizable values lack eligible supporting claims. |
| `value_group_rejections.one_eligible_claim > 0` | A single eligible claim lacks qualifying official evidence. |
| `value_group_rejections.no_independent_pair > 0` | Multiple eligible claims failed to establish independence. |
| `pairs_rejected > 0` | Inspect `pair_vetoes` for shared sources or other relationship failures. |
| `promotion_policy_absent == 1` | The missing policy prevents reviewed official-source qualification. |
| `new_candidates_if_promoted > 0` | Current proposals await persistence. |
| Daily `fact_candidates_total > 0`, `facts_total == 0` | Candidates are stored and no internal facts currently qualify. |

## Reading reports

`new_valid_sources` counts registered domains outside the active frozen seed;
`new_venues` counts identities absent by both normalized name and domain.
Examples include their URL and discovery provenance. Pagination, PDF, and OCR
counts describe stored successful work, not inferred coverage.

Filled gaps require explicit original-source facts and include evidence URLs.
`not_extracted` means a field cue or attachment needs extractor work;
`absent_in_source` requires documented multi-page/counterpart/attachment
coverage; `inaccessible` means all attempted source pages were blocked;
`conflict` requires review of different facts from distinct source URLs.
An open gap still lacks sufficient evidence or exhausted coverage. Third-party
claims do not fill gaps. Historical values are kept in `field_changes`.
In `active/active.sqlite3`, `confirmations` records distinct fact observations
that repeat a venue field version's value. Each row links the repeat observation
to its field version and stores the observation time. Replaying an observation
uses its original link, including after a newer field version is recorded.

`duplicate_check.total` must be zero. A positive value requires investigating
the reported table's natural keys before using exports. `structure_alerts`
and `needs_extractor_review` identify changed layouts or lost extraction;
do not interpret them as evidence that a field is absent. Provider states and
inaccessible reasons explain unavailable discovery paths. Request usage includes
robots/API requests, while daily bodies and auxiliary requests have separate
caps. AI cost is always zero; requests per fact is also reported.

The Instagram connector is a stub: disabled by default, with a gate requiring
explicit enablement, the KST hour 13, and a configured session-state path.
Even an open gate makes no network or browser call. Never add session material
to the checkout or logs. Session-file Playwright collection is not supported.

## Continuous seed discovery and collection

Run from the checkout using external active and Tavily state.

```sh
python3 -m hanset_active seeds discover
python3 -m hanset_active seeds discover --source licenses --source sitemaps
python3 -m hanset_active seeds discover --source tavily --max-calls 10
```

Sources are `licenses`, `directories`, `sitemaps` and `tavily`. The command
reports new, resolved, duplicate, rejected and promoted transitions overall and
by source. Overlapping discovery returns `already_running`. Collection has its
own run lock and can pick up committed targets between discovery pages, even
after its daily plan freezes.

License discovery reads the mode-`0600` file at `HANSET_DATAGO_KEY_FILE`, which
defaults to `/workspace/.secrets/datago_key`. A missing file reports
`skipped:no_key`. Each dataset completes one full pass and then replays an
inclusive update watermark. A failed page resumes at its saved cursor. Only
projected business identity and license fields are retained. Coordinates carry
their original EPSG:5174 CRS.

The shared Tavily ledger preserves KST day counters and records reported credit
usage without an internal daily cap. `--max-calls` bounds Tavily dispatches for
one invocation. Zero skips Tavily. Provider quota exhaustion stops Tavily for
the invocation and records `tavily_provider_quota`. Use the free plan with paid
usage disabled. Billing changes require 준태님's approval. [Tavily ledger](IG_DAEMON.md#persistent-usage-ledger)

The discovery wrapper records results under `HANSET_ACTIVE_DIR/logs`.
Incomplete license and sitemap passes resume at the next invocation.
Scheduled active, web collection, and seed discovery run bounded proxy preflight.
If the proxy is down or the exit IP mismatches, the run continues on the box IP
and logs one `proxy_fallback_direct` event. Invalid configuration
(`proxy_invalid`) and a refusal from the exit check (`proxy_check_refused`) stop
collection. The status object `web_egress` (`egress` for seed discovery) contains
`event`, `mode` (`direct`), `reason` (`proxy_unavailable` or
`proxy_exit_mismatch`), and `phase` (`preflight` or `mid_run`).
Instagram intake remains an operator summary plus the post URL.
[Scheduler installation](#cron) · [Web collector](COLLECTOR.md)

## Offline validation

```sh
python3 -m pytest tests/active_bot -q
```

Tests use loopback HTTP and fake clocks. PDF/OCR tests skip when their system
binary is unavailable; the crash test kills a test subprocess after a persisted
raw insert. Active entry points share an exact-hostname request lock. Robots
checks, Crawl-delay, and the five-second minimum interval apply to listed
Korean news hosts. Other hosts have no crawl delay.
