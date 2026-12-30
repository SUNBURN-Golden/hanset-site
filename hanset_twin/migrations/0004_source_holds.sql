-- A re-extraction rebuilds candidates, never the identity of the observation.
CREATE TABLE IF NOT EXISTS source_holds (
    origin_ref TEXT PRIMARY KEY,
    policy_version TEXT NOT NULL,
    reason TEXT NOT NULL,
    held_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_checks (
    cand_id TEXT PRIMARY KEY,
    policy_version TEXT NOT NULL,
    revision INTEGER NOT NULL,
    evidence_key TEXT NOT NULL
);
