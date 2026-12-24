# HANSET Linux local collector

This package is independent of `site/`. It never imports the builder, writes CSVs,
`site/content/`, `data/verified/`, or the legacy pipeline JSON, or publishes anything.
Every report declares `auto_publish_to_site: false`. Operational review and site
publication remain separate work.

## Run

Python 3.11+ and SQLite are sufficient for HTTP collection, intake and reporting.
Run from the repository root:

```bash
python3 -m crawler report --queue data/pipeline/queue.json --format json
python3 -m crawler report --format json
python3 -m crawler --config /outside-repository/approvals.json candidate https://source.test/guide
python3 -m crawler --config /outside-repository/approvals.json worker --once
python3 -m crawler --config /outside-repository/approvals.json serve --bind 127.0.0.1
```

`serve` maintains the extension intake and expiry supervisor. Use `worker --once`
in a separate process for scheduled HTTP/browser jobs; each invocation processes
at most one due body. Run it repeatedly under your local supervisor. Live owners
are preserved when these processes share the database. No scheduler or deployment
integration is installed by this package.

State defaults to `$XDG_STATE_HOME/hanset-collector/collector.sqlite3`, or
`~/.local/state/hanset-collector/collector.sqlite3`. `--state` specifies another
external SQLite file. Repository paths, including symlink targets, are refused.
Read-only reporting does not initialize a database. SQLite transactions reserve
candidate/body/attempt budgets atomically; failed and uncertain attempts are not
refunded. Budgets reset by the worker's KST day; domain holds and backoff do not.

## Explicit approvals

The shipped policy registry is empty, so no source is fetched until approved.
Legacy `sources.json` descriptions confer neither access nor official trust.
Candidate registration and manual clipping of an already open public tab do not
require network approval. Unapproved manual clips remain clues and cannot grant
HTTP/browser access or official trust. Reservations, quotas and privacy checks
still apply before the extension reads any body.
Create an external JSON override, for example with synthetic hostnames replaced
by reviewed sources:

```json
{
  "extension_origins": ["chrome-extension://YOUR_INSTALLED_EXTENSION_ID"],
  "seeds": ["https://source.test/feed"],
  "policies": [{
    "origin": "https://source.test",
    "paths": ["/feed", "/guides/kr", "/guides/en"],
    "public": true,
    "browser": true,
    "follow_links": true,
    "official_venues": ["example-central"],
    "field_rules": [{
      "field": "rates",
      "pattern": "Admission (?P<value>[0-9]+) KRW",
      "scope": {"currency": "KRW", "unit": "visit"}
    }]
  }],
  "venues": [{
    "venue_id": "example-central",
    "branch": "Central",
    "aliases": ["Example KR", "Example EN"],
    "urls": ["https://source.test/guides/kr", "https://source.test/guides/en"]
  }],
  "document_relations": [{
    "id": "reviewed-translation",
    "urls": ["https://source.test/guides/kr", "https://source.test/guides/en"]
  }]
}
```

Path approvals are exact paths or subtrees, not arbitrary string prefixes.
Korean news hosts use live robots.txt and a reviewed snapshot with a review
date at most 90 days old. The reviewed `disallow`, `crawl_delay`, and
`robots_reviewed_at` only govern news hosts. Other hosts use explicit path
approval, with no robots gate or crawl delay. Public Naver non-news pages are
eligible as third-party evidence. Naver news hosts follow the news policy.
Additional script and API origins need separate path approvals. Declined venues
remain excluded. Never approve authentication, paywall, or technical block
bypass.

Use a separate path policy with `adapter` set to `rss`, `atom`, `sitemap`,
`crossref`, `pubmed`, `search`, or `links` for discovery endpoints. PubMed accepts
E-utilities JSON `result.uids` or `esearchresult.idlist`; Crossref reads
`message.items[].URL`, search reads `results[].url`. An approved search endpoint
must use an explicit reviewed URL format (generic search/pagination traps are
rejected). `research: true` marks scientific metadata sources; it does not verify
facility facts or generate health claims. No API credentials are required or
handled. Seed depth is zero and discovered links stop at depth two. Cursor
digests and normalized URLs persist in checkpoints; repeated cursors stop.
`recheck_seconds` can set a reviewed source cadence (minimum 300 seconds).

Daily defaults are 500 new candidates, 200 new bodies, and 200 total attempts
per KST day. Requests use the fixed
`HANSET-Collector/1.0 (+mailto:hanset@soulbound.co.kr)` User-Agent and are
serialized by exact hostname. News requests have a five-second minimum interval
or the longer applicable Crawl-delay.
Redirects, resources, bytes and job duration are also bounded. Volatile rates,
hours and closures are rechecked before new discovery.

HTTP and browser jobs stop on 202, 401, 402, 403, 407 or 451 and hold the exact
responding hostname for 24 hours. Visible access denials, login or subscription
walls, password fields and challenge instructions (including inside forms) cause
the same hold. Passive CAPTCHA widgets, hidden templates and ordinary contact
forms alone do not trigger a hold. A refusal ends the job without another route
or account. The audit stores a fixed reason code. Existing longer holds survive.
429 and 503 honor Retry-After with one-hour and five-minute defaults respectively.
Other 5xx responses back off for five minutes. Three consecutive server failures
require operator intervention. A successful response resets the failure streak.

Browser evidence requires a completed main-frame HTTP 200 HTML or XHTML document.
Each redirect and subsequent navigation goes through the gate and invalidates
the previous document. The final URL and navigation number must match the latest
approved response. Subresources cannot establish eligibility. After settling,
the renderer checks for visible walls across the document, including overlays
outside the evidence region. Form contents stay out of evidence and diagnostics.

Disallowed discovered links are skipped individually; a full candidate budget
pauses discovery and saves progress without discarding the fetched parent page.

## Evidence and review

Records retain URL/title/source, nullable publication date with reason, worker
collection time, venue identity, facts, evidence locations, document group,
privacy/schema version and current workflow stage. Missing facts mean `확인 중`;
facts older than 90 days mean `오래됨`. Supported fields are `place_name_kr`,
`place_name_en`, `branch`, `rates`, `hours`, `booking`, `foreigner_conditions`,
`closures`. Each fact has value, scope, quote, locator, evidence ID, source type,
source URL, checked date and its own verification status. Foreigner-condition
keys are exactly:

```text
public_access restriction booking kr_phone card english full_price
scrub_fee last_entry closures age_tattoo_attire
```

Rules extract only from sanitized minimal regions. Optional caller-provided
facts are also schema checked; they cannot set trust or workflow. Blog/news
rates are `clue_rate`; only a local approved official venue source can supply
`official_rate`. Both still require explicit evidence review before verification.
Matching scoped conflicting values retain both evidence IDs and values. Past,
nonoverlapping rate periods are not current conflicts. Rechecks append immutable
observations and replace current facts using worker order, not client timestamps.
An unchanged, fresh selected fact set retains its verified/public-pending review
on recheck, with new observation IDs linked to the selection. Changed evidence,
staleness, revoked approval or unresolved conflicts require review again.

```bash
python3 -m crawler --config /outside-repository/approvals.json show RECORD_ID
python3 -m crawler --config /outside-repository/approvals.json verify RECORD_ID EVIDENCE_ID
python3 -m crawler --config /outside-repository/approvals.json resolve-conflict CONFLICT_ID EVIDENCE_ID reason_code
python3 -m crawler --config /outside-repository/approvals.json publish-pending RECORD_ID
```

`show` returns the saved record with two fields computed at read time.
`pipeline_stage` is the saved stage, `effective_stage` is the stage used in
`report` counts, and `review_blocker` is the reason for a current demotion or
`null` when the current review check applies no demotion. A record saved as
publish-pending with revoked official approval returns these values.

```json
{
  "pipeline_stage": "5_publish_pending",
  "effective_stage": "2_source_checked",
  "review_blocker": "official_approval_revoked"
}
```

Both reads preserve local history, which retains past demotion reasons.
`show`, `verify` and `publish-pending` return `unknown_record` with exit status
2 when the requested record ID is missing.

Conflict decisions retain review history. Selected facts are revalidated on
public-pending designation; conflicts or staleness return records to review.
Even `publish-pending` writes only the local DB. Research metadata does not use
venue-fact verification to promote scientific claims.

Venue IDs are branch-specific operator mappings. Alias matches additionally
require a matching branch. Document groups use approved translation/syndication
relations, canonical DOI/PMID URLs, or sufficiently long sanitized fingerprints.
Short generic snippets retain independent URL groups. Duplicate records retain
their source, representative ID and facts, including conflicting translations.

## Privacy and browser boundary

HTTP original bytes remain bounded in memory. HTTP, browser and clipper extraction
select the first literal `main` or `article` in the active document. Generic
containers, `section` and `role="main"` do not qualify. Markup inside templates,
scripting-enabled `noscript`, scripts, styles, textareas, titles and iframe
fallbacks cannot claim the first region. A real region inside a hidden container,
form, navigation element or SVG still counts as the first candidate.

No candidate yields `missing_minimal_region`. An excluded candidate or ancestor
yields `private_region`. An eligible candidate without permitted text yields
`empty_region`. Neither failure permits fallback to a sibling. Contextual privacy
screening still applies. Whole-document browser refusal checks run independently
before extraction and never supply evidence.

All channels exclude entire branches marked by `hidden`, trimmed case-insensitive
`aria-hidden="true"`, any `contenteditable` value, or the substrings `private`,
`profile`, `message`, `comment` or `chat` anywhere in an ID or class, ignoring case.
Forms and controls, SVG, headers, footers, navigation and the inert content above
are excluded. Any inline `display:none`, `visibility:hidden` or
`visibility:collapse` declaration excludes the branch even if overridden.
HTTP cannot resolve stylesheets or layout. Both browser paths additionally check
computed styles on connected elements and require layout boxes for the candidate.

Permitted nested regions contribute to the outer locator. The filtered content
supplies the 2,000-character excerpt, worker facts and 400-character evidence
quote. HTTP uses the same scope for discovered links and approved full-text
archives before excerpt truncation. Only the first eligible head title supplies
metadata (up to 240 characters). Explicit restrictions apply to the title and
its ancestors without requiring rendered layout. Body titles never contribute.

Shared fixtures cover structural behavior across HTTP, Node and Chromium.
`http_only` cases isolate parser repair and streaming bookkeeping differences.

Text, titles, URLs, nested fields and quotes are filtered again before DB
acceptance and AI export.
Public restrictions such as `투숙객·회원 전용` or `members only` are facility facts;
member-only conversations are private context and remain rejected. URL checks use
decoded text, while stored/request URLs use percent-encoded paths and IDNA hosts.
Personal contexts that cannot be safely minimized are rejected with reason codes;
raw rejected text is never quarantined or logged. Regex heuristics cannot prove
arbitrary prose is free of private information; questionable material needs human
review and must not be sent to a model. Injection lines are removed, and the AI
payload has no tools, verification or publication authority. This package does
not call a model or execute page instructions.

Only the HANSET contact survives by default. Exact public representative contacts
may be approved in external `public_contacts`; never put them in repository
config, fixtures or site files. Full text is off by default. An exact URL must
have both `archive_enabled: true` and a `full_text_permissions` approval before
sanitized full text can enter the external archives table. Photos, HAR, video,
browser profiles and screenshots are not collector outputs.

See [Mandatory browser integration](#mandatory-browser-integration) for the
separate browser installation and Linux prerequisites. The Linux browser runner
starts the driver and Chromium in a fresh network namespace with loopback down,
no routes and no external interfaces, and checks this before launch. Profiles
and temporary files live on private tmpfs. The runner aborts on isolation failure
and exposes only bounded stdin/stdout IPC. Browser environment variables are
restricted and no proxy/cookie/token headers are relayed. A host-side gate pins
public DNS-resolved IPs, keeps TLS hostname verification enabled and validates
each redirect and resource before connecting.
DNS answers must all be public: benchmark addresses (`198.18.0.0/15`), their
IPv4-mapped IPv6 equivalents, and mixed public/nonpublic answers are rejected
before constructing a connection. A public address in the same answer never
permits connecting past a forbidden address.
Service workers, frames, popups, WebSockets, downloads, media and authentication
are blocked. Route fulfillment never calls `continue_()` or Playwright fetch.

Extension-submitted jobs additionally require a fresh permission challenge before
start and each outbound request. The extension answers through the fixed intake
using `chrome.permissions.contains`; a stored grant alone never suffices. The
extension's consent responder runs briefly after submit/resume. If it terminates,
goes offline or loses host permission, new challenges fail closed without opening
a destination connection. Resume renews the responder; it grants no body budget.

Reservations bind clip/document/URL, KST day, generation and domain epoch. Begin
must succeed before extraction, and previous-day/expired results cannot commit.
Expiry changes authority to revoking; only the trusted supervisor can free domains
after active sockets and recorded process identities have drained. Unknown owners
stay held. PID start ticks prevent signalling reused PIDs. Already committed exact
payload replays return the original ACK; uncommitted late results are rejected.
Manual DOM extraction creates no worker network request or managed browser process;
the user's existing tab is not navigated or terminated by the worker.

## Reports and tests

The five exclusive current stages are candidate, source checked, deduplicated
out, verified, and publish pending. Unique venues per stage are **not additive**.
Milestones and quota lifecycle counts are separate. Legacy reports derive 44
candidates (three missing URLs) and 31 previously published venues from individual
inventory; legacy summary-only values are never treated as processing evidence.
Discovery indexes have separate operational progress (`discovery_indexes`) and
do not add placeholder evidence to the five-stage or identity counts. The worker
registers seeds within the candidate quota and reconciles scheduled records before
selecting a body. An explicitly configured seed reuses the existing record if its
URL was previously clipped. An expired Korean news robots review leaves the registry available
for reports and manual intake and holds the individual seed without a network request.
After the worker runs, `show` exposes `access_hold = "robots_review_stale"` on the
held record and `report` includes it in `access_holds`. The worker audits a hold
when it is set or its reason changes. After a renewed robots review is recorded
in the registry, the next `worker --once` reloads it and clears the hold if the
seed is approved. Collection then follows the usual cadence and access checks.
Robots-review age checks use the same injected worker clock as quotas and evidence.

Run each suite from the repository root. Use a Python 3.11+ test virtual
environment with `pytest` for the Python suites. Keep test and browser
dependencies separate from the static site's build environment.

### Linux crawler unit tests

Use Linux with Python 3.11+, SQLite and writable temporary storage.

```bash
python3 -m pytest -q tests/test_collector_pipeline.py tests/test_minimal_html.py \
  tests/test_store_lock.py tests/test_url_include.py
```

### Node clipper tests

Use Node.js with its built-in test runner and Python 3 on PATH for the
standard-library HTML fixture adapter.

```bash
node --test tools/chrome-clipper/tests/*.test.mjs
```

### Active collector tests

Install the Python dependencies with
`python3 -m pip install 'requests[socks]' beautifulsoup4 lxml Pillow`. The SOCKS
extra is required for the proxy tests. Use Linux with Bash and `flock` for the
cron tests. Install `pdftotext` and Tesseract with English and Korean language
data to exercise PDF and OCR coverage.

```bash
python3 -m pytest -q -rs tests/active_bot
```

### Twin and explicit evidence tests

Use the active collector test environment.

```bash
python3 -m pytest -q tests/twin
```

### Data foundation tests

Install the data foundation requirements in the test environment.

```bash
python3 -m pip install -r data_foundation/requirements.txt
python3 -m pytest -q tests/data_foundation
```

### Mandatory browser integration

Provision a Linux host with Chromium's OS libraries, util-linux `unshare` and
`mount`, enabled user, network, mount and PID namespaces, procfs, and support
for mounting tmpfs in the user namespace. Install iproute2, OpenSSL, Xvfb with
`xvfb-run` and `xauth`, and `xdotool`. Install the browser requirements and
Chromium from the Python test environment. Place the virtual environment and
Chromium installation outside `/tmp` because the browser runner mounts a
private tmpfs there.

```bash
python3 -m pip install -r crawler/requirements-browser.txt
python3 -m playwright install chromium
```

```bash
python3 -m pytest -q tests/integration
```

Run this suite for every browser or clipper change. Missing prerequisites fail
the run. The suite uses a disposable outer namespace with synthetic DNS, TLS
servers and destination packet/connection monitoring. It exercises real
redirects, JS navigation, frames, popup/fetch requests, service workers, rebinding,
IPv4/IPv6, interception absence, gate failure and missing isolation. Coverage
includes approved-host benchmark A records, mapped benchmark AAAA records,
and mixed public/nonpublic DNS answers through HTTP and browser requests,
redirects, JS navigation, fetch and script subresources. Reachable benchmark
sinks and packet monitoring verify rejection before connection; fixture DNS
answers and gate rejection reasons are also checked. Synthetic addresses, DNS,
certificates and listeners exist only inside the disposable test namespace.
The extension test drives an actual optional-permission prompt, offline intake,
lost begin/ACK, service-worker termination and permission withdrawal. The test
asserts that the browser case exits successfully and reports
`forbidden_connections=0 forbidden_packets=0`.

For the static site, see [Release build verification](../README.md#release-build-verification).
