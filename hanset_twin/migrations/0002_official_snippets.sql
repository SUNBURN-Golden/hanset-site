-- Rebuild the parent and its dependent table with foreign keys enabled.
ALTER TABLE candidates RENAME TO candidates_previous;
ALTER TABLE work_items RENAME TO work_items_previous;

CREATE TABLE work_items(item_id TEXT PRIMARY KEY, origin TEXT NOT NULL CHECK(origin IN ('active_store','verified_csv','official_snippet')), canonical_url TEXT NOT NULL, source_url TEXT, fetched_at TEXT NOT NULL, content_hash TEXT NOT NULL, changed INTEGER, seq INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE candidates(cand_id TEXT PRIMARY KEY, item_id TEXT NOT NULL REFERENCES work_items(item_id), seq INTEGER NOT NULL, subject_ref TEXT NOT NULL, branch_id TEXT REFERENCES entities(entity_id), field TEXT NOT NULL, value_json TEXT, unit TEXT, label TEXT, source_type TEXT, source_url TEXT, quote TEXT, locator TEXT, origin_ref TEXT NOT NULL, observed_at TEXT NOT NULL, verdict TEXT, verdict_reason TEXT);

INSERT INTO work_items SELECT * FROM work_items_previous;
INSERT INTO candidates SELECT * FROM candidates_previous;
DROP TABLE candidates_previous;
DROP TABLE work_items_previous;
