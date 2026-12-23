from .ontology import REQUIRED_SLOTS, excluded_branches
from .query import q_rapid_cold_foreigner_day_pass, q1_excluded

def summary(db, today):
    one = lambda sql: [tuple(r) for r in db.execute(sql)]
    q = q_rapid_cold_foreigner_day_pass(db, today)
    non_venue_names = [name for _, name, reason in excluded_branches(db) if reason == 'not_a_venue']
    entities = dict(one('SELECT entity_type,count(*) FROM eligible_entities GROUP BY 1'))
    required = set(REQUIRED_SLOTS)
    covered = sum((etype, kind, attr) in required for etype, kind, attr in one('''
        SELECT e.entity_type, e.kind, f.attribute FROM eligible_entities e JOIN facts f USING(entity_id)
        JOIN eligible_entities b ON b.entity_id=e.parent_id AND b.entity_type='branch'
        WHERE f.effective_to IS NULL AND f.status IN ('fact','source_claim')
        GROUP BY b.entity_id,e.entity_type,e.kind,f.attribute
    '''))
    return {
        'required_slots': {'with_evidence': covered, 'total': len(required) * entities.get('branch', 0)},
        'entities_by_type': entities,
        'entities_by_type_all': dict(one('SELECT entity_type,count(*) FROM entities GROUP BY 1')),
        'excluded_entities_by_type': dict(one('''SELECT entity_type,count(*) FROM entities
            WHERE entity_id NOT IN (SELECT entity_id FROM eligible_entities) GROUP BY 1''')),
        'rejected_subjects': dict(one('''SELECT resolution,count(*) FROM candidate_branches
            WHERE resolution IN ('not_sauna','not_a_venue') GROUP BY 1''')),
        'facts_by_status_open': dict(one('SELECT status,count(*) FROM facts JOIN eligible_entities USING(entity_id) WHERE effective_to IS NULL GROUP BY 1')),
        'facts_by_status_all': dict(one('SELECT status,count(*) FROM facts GROUP BY 1')),
        'closed_periods': dict(one("SELECT closed_reason,count(*) FROM facts WHERE effective_to IS NOT NULL GROUP BY 1")),
        'non_venue_branches': {'count': len(non_venue_names), 'names': non_venue_names},
        'open_conflicts': dict(one("SELECT reason,count(*) FROM conflicts WHERE state='open' GROUP BY 1")),
        'review_queue': dict(one("SELECT kind,count(*) FROM review_queue WHERE state='open' GROUP BY 1")),
        'quality_issues': dict(one("SELECT check_id,count(*) FROM quality_issues WHERE state='open' GROUP BY 1")),
        'stage_failures': dict(one("SELECT state,count(*) FROM stage_failures GROUP BY 1")),
        'q1': {'branches': len(q), 'verdicts': {v: sum(x['verdict'] == v for x in q) for v in ('yes', 'no', 'unknown')},
               'answered_criteria_total': sum(x['answered_criteria'] for x in q), 'criteria_total': 5 * len(q),
               'by_criterion': {c: {s: sum(x['criteria'][c] == s for x in q) for s in sorted({x['criteria'][c] for x in q})} for c in (q[0]['criteria'] if q else {})}},
        'q1_excluded_branches': [x['name'] for x in q1_excluded(db)],
    }
