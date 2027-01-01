"""Ordered gap strategies translated to idempotent backfill tasks."""
import re
from ..scheduler import enqueue
from ..config import load_profile
from ..util.followups import allows_followup, portal_domains
STRATEGIES=('site_links','lang_counterpart','attachments','images','search','directory')
# Same-domain guide/info pages are eligible follow-up targets for Q1 policy fields even
# when the anchor text carries none of the field keywords (e.g. a bare "이용안내" link).
GUIDE_FIELDS = {'rapid_cold_plunge', 'foreigner_policy', 'tattoo_policy', 'cold_bath_temp_c',
                'access_policy', 'price_day_pass', 'hours', 'closures'}
GUIDE_SLUG = re.compile(r'이용\s*안내|시설\s*안내|요금|FAQ|facilities?|guide|안내|price|rates?|hours|rules|규정', re.I)

def followups(db,venue,field,documents=(), *, strategy,clock=None,depth=0):
    if strategy not in STRATEGIES: raise ValueError('Unknown gap strategy')
    if depth>2: return []
    config=next(f for f in load_profile()['fields'] if f['id']==field)
    keywords=config['keywords_ko']+config['keywords_en']
    from .listings import known
    tasks=[]; portals=portal_domains() | known(db)
    if strategy in ('search','directory'):
        payload={'query':f'"{venue["name"]}" {keywords[0]}','field':field,'strategy':strategy}
        task=enqueue(db,kind=strategy,payload=payload,venue_id=venue['venue_id'],task_class='backfill',discovered_via='reverse:'+strategy,clock=clock,gap_importance=config['importance'])
        return [task] if task else []
    for document in documents:
        for link in document.get('links',[]):
            if not allows_followup(venue,link['url'],strategy,portals): continue
            text=(link['url']+' '+link.get('text','')).casefold();kind=link['kind']
            guide = field in GUIDE_FIELDS and GUIDE_SLUG.search(link['url'] + ' ' + link.get('text', ''))
            match=(strategy=='site_links' and kind in ('internal','external') and (field in link.get('fields', ()) or any(k.casefold() in text for k in keywords) or guide)) or (strategy=='lang_counterpart' and (link.get('hreflang') or re.search(r'/en/|/ko/',text))) or (strategy=='attachments' and kind=='attachment') or (strategy=='images' and kind=='image_notice')
            if match:
                task=enqueue(db,kind='ocr' if strategy=='images' else 'fetch',url=link['url'],depth=depth+1,payload={'field':field,'strategy':strategy},venue_id=venue['venue_id'],task_class='backfill',discovered_via='reverse:'+strategy,clock=clock,gap_importance=config['importance'])
                if task: tasks.append(task)
    return tasks
