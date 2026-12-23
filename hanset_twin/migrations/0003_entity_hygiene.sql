CREATE TABLE entity_exclusions(
    entity_id TEXT PRIMARY KEY NOT NULL REFERENCES entities(entity_id),
    reason TEXT NOT NULL,
    excluded_at TEXT NOT NULL,
    policy_version TEXT NOT NULL
);
CREATE TABLE subject_rejections(
    item_id TEXT NOT NULL REFERENCES work_items(item_id),
    subject_ref TEXT NOT NULL REFERENCES candidate_branches(subject_ref),
    reason TEXT NOT NULL,
    rejected_at TEXT NOT NULL,
    PRIMARY KEY(item_id, subject_ref)
);
CREATE INDEX candidate_branch_id ON candidate_branches(branch_id);
CREATE INDEX candidates_subject ON candidates(subject_ref);
CREATE INDEX entities_parent ON entities(parent_id);

-- Only branch exclusions propagate. Keep the original parent in entities for audit.
CREATE VIEW excluded_subtrees AS
WITH RECURSIVE hidden(entity_id, reason) AS (
    SELECT entity_id, reason FROM entity_exclusions JOIN entities USING(entity_id)
    WHERE entity_type='branch'
    UNION ALL
    SELECT e.entity_id, h.reason FROM entities e JOIN hidden h ON e.parent_id=h.entity_id
)
SELECT * FROM hidden;

CREATE VIEW eligible_entities AS
SELECT e.entity_id, e.entity_type,
       CASE WHEN p.entity_id IS NULL THEN e.parent_id END AS parent_id,
       e.kind, e.name, e.qualifiers, e.created_at, e.origin
FROM entities e LEFT JOIN entity_exclusions p ON p.entity_id=e.parent_id
WHERE e.entity_id NOT IN (SELECT entity_id FROM entity_exclusions)
  AND e.entity_id NOT IN (SELECT entity_id FROM excluded_subtrees);

ALTER TABLE service_views RENAME TO service_view_cache;
CREATE VIEW service_views AS
SELECT c.* FROM service_view_cache c JOIN eligible_entities e ON e.entity_id=c.branch_id
WHERE e.entity_type='branch';
