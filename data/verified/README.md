# Verified feeds (written by the HANSET operations bot)

- `events.json`: `{"version":1,"updated":"YYYY-MM-DD","events":[{"id","title","category":"hyrox|crossfit|run|sauna|yoga|other","start":"YYYY-MM-DD","end":"YYYY-MM-DD|null","city","venue","official_url","source_url","verified_on","price_note"?}]}`
- `creators.json`: `{"version":1,"updated":"YYYY-MM-DD","creators":[{"id","display_name","handle":"@...","platform":"instagram|youtube|other","profile_url","focus":["hyrox"],"city"?,"verified_on"}]}`

Build rules (`site/verified.py`): https URLs only; missing/invalid required field = item dropped with a WARN;
phone/email-like text = item dropped; events that ended before the build date are skipped; sorted by date (creators A–Z).
Missing or empty file = section hidden, no crash. No photos/avatars are loaded; creators show initials.
`examples/*.json` hold fake data marked `"example": true` — always skipped, used only by `build_site.py --verified-examples` previews (never with `--release`).

## Official page snippets for the twin

The operator fills `official_snippets.jsonl` with one JSON object per line. Each row needs the exact
`saunas.csv` or registered active-store branch name as `branch`, the official page's `source_url`, and the local verification date as
`checked_at` (`YYYY-MM-DD`). Copy an explicit statement from that page verbatim into `quote` (1–240
characters), with no phone numbers or personal data. Set `page_sha256` to the SHA-256 of the complete
normalized page text containing the quote. `hanset_active.util.hashing.content_hash(page_text)`
applies HANSET's text normalization before hashing.

Use the venue's own public site. Do not scrape Instagram or Naver. Leave a gap open when the page
doesn't say anything about it. The `negative` key is unsupported. An empty file is valid. See the
[twin documentation](../../docs/ontology/QUESTIONS.md#official-page-snippets) for ingestion and withdrawal.
