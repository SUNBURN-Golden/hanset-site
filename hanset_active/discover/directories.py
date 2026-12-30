"""Public directory adapters using the common guarded discovery budget."""
from urllib.parse import urlencode
from ..crawl_policy import is_korean_news, is_naver
from .search import Tavily, Nominatim, DiscoveryDeferred, usable_providers, provider_names, provider_retry_at
from .sitemaps import expand, expand_feed, list_pages

def discover(context, directory):
    if not directory.get('enabled',True): return []
    kind=directory['kind'];url=directory['url']
    if kind=='sitemap': return expand(context,url,max_candidates=directory.get('max_candidates',60),slug_include=directory.get('slug_include',()),slug_exclude=directory.get('slug_exclude',()),child_include=directory.get('child_include',()),via='directory:'+directory.get('id','sitemap'))
    if kind=='rss': return expand_feed(context,url)
    if kind=='html_list': return list_pages(context,url,max_pages=directory.get('max_pages',8),url_filter=directory.get('url_filter',''))
    if kind!='osm_search': raise ValueError('Unknown directory kind')
    names=provider_names(directory,[p.name for p in context.providers] if context.providers is not None else None)
    available=usable_providers(context.db,clock=context.clock,names=names)
    if not available:
        if context.task_id: raise DiscoveryDeferred(next_at=provider_retry_at(context.db,names,clock=context.clock))
        return []
    cursor=context.progress('osm')
    combinations=[(region,venue_type) for region in context.profile['regions'] for venue_type in context.profile['venue_types']]
    if available[0]=='tavily':
        provider=next((p for p in context.providers or [] if p.name=='tavily'),None)
        if provider is None: provider=Tavily(context.get,context.db,clock=context.clock,context=context)
        tasks=[]
        for index,(region,venue_type) in enumerate(combinations):
            if index<cursor: continue
            query=f'{venue_type["en_terms"][0]} {region["osm_city"]} official website'
            hits=provider.search(query,'en',3)
            if not provider.completed:
                raise DiscoveryDeferred(provider.reason,provider_retry_at(context.db,['tavily'],clock=context.clock))
            for hit in hits:
                task=context.candidate(hit.url,text=hit.title+' '+hit.snippet,via='directory:osm_search:tavily')
                if task: tasks.append(task)
            context.save_progress('osm',index+1)
        return tasks
    if available[0]!='nominatim':
        raise DiscoveryDeferred()
    provider=next((p for p in context.providers or [] if p.name=='nominatim'),None)
    if provider is None: provider=Nominatim(context.get,context.db,clock=context.clock,endpoint=url)
    tasks=[]
    for index,(region,venue_type) in enumerate(combinations):
        if index<cursor: continue
        result=None
        for page in range(min(8,directory.get('max_pages',8)) if directory.get('paginate') else 1):
            if not context.remaining:
                if context.task_id: raise DiscoveryDeferred('tavily_run_limit')
                return tasks
            query=f'{venue_type["en_terms"][0]} {region["osm_city"]}'
            params=provider.params(query,'en',10);params['offset']=page*10
            result=provider.getter(url+'?'+urlencode(params),kind='api')
            if not result or not result.ok:
                provider.state('inaccessible',result.reason if result else 'budget exhausted');break
            hits=provider.parse(result,10)
            if not hits: break
            added=0
            for hit in hits:
                task=context.candidate(hit.url,text=hit.title+' '+query,name=hit.name,website=hit.website,city=region['osm_city'],region=region['id'],via='directory:osm_search')
                if task: tasks.append(task);added+=1
            if not added: break
        if not result or not result.ok:
            if context.task_id: raise DiscoveryDeferred()
            return tasks
        context.save_progress('osm',index+1)
    return tasks


def detail(content, url, profile, *, public_source=False):
    """Parse an explicitly configured directory detail; return sanitized identity."""
    import re
    from bs4 import BeautifulSoup
    from urllib.parse import urlsplit, urljoin
    from ..extract import html
    from ..util.pii import strip_pii
    from ..util.urls import canonicalize, is_collect_denied, is_excluded, registrable_domain
    from ..util.followups import portal_domains
    directory=next((d for d in profile.get('directories',[]) if d.get('directory') and
                    ((urlsplit(url).hostname or '')==urlsplit(d['url']).hostname or (urlsplit(url).hostname or '').endswith('.'+(urlsplit(d['url']).hostname or '')))),None)
    if not directory: return None
    soup=BeautifulSoup(strip_pii(content),'lxml')
    node=soup.select_one('meta[property="og:title"]')
    title=node.get('content','') if node else ''
    if not title:
        node=soup.select_one('h1') or soup.title
        title=node.get_text(' ',strip=True) if node else ''
    name=re.split(r'\s*[|｜]\s*|\s+[-–]\s+',title)[0].strip()
    doc=html.extract(content,url)
    external=[];portals=portal_domains(profile)|{registrable_domain(url)}
    for link in doc['links']:
        if public_source:
            from .candidates import public_url
            if not public_url(link['url']) or link['kind'] in ('image','image_notice','attachment'):
                continue
        elif link['kind']!='external' or is_collect_denied(link['url']) or is_excluded(link['url'],link['text']):
            continue
        if urlsplit(link['url']).hostname==urlsplit(url).hostname: continue
        # The portal's own sub-sites (e.g. other-language hosts) are never the venue website.
        if (registrable_domain(link['url']) in portals
                or is_naver(link['url']) or is_korean_news(link['url'])):
            continue
        external.append(link)
    labelled=set()
    for anchor in soup.select('a[href]'):
        parent=anchor.find_parent(['tr','dd','p','li']) or anchor
        if re.search(r'홈페이지|website|homepage',parent.get_text(' ',strip=True),re.I):
            try: labelled.add(canonicalize(urljoin(url,anchor['href'])))
            except ValueError: pass
    external.sort(key=lambda link:0 if canonicalize(link['url']) in labelled else 1)
    website=canonicalize(external[0]['url'], preserve_path=public_source) if external else ''
    address=''
    for node in soup.select('tr,dl,p,address,li'):
        text=node.get_text(' ',strip=True)
        match=re.search(r'(?:주소|Address)\s*[:：|]?\s*(.{3,180})',text,re.I)
        if match:
            address=strip_pii(match[1]);break
        if node.name=='address':
            address=strip_pii(text)[:180];break
    return dict(name=strip_pii(name),website=website,address=address,directory_id=directory['id'],low_prior=directory.get('low_prior',False),document=doc)


def public_listing(get, origin, validate, *, structured_entries=None):
    """Yield same-directory pages and their public detail links and entities."""
    from collections import deque
    from urllib.parse import urljoin
    from .web_seeds import page_identity
    from ..extract import html
    from ..util.urls import registrable_domain
    import re

    domain = registrable_domain(origin)
    queue, visited, hashes = deque([origin]), set(), set()

    def allowed(target):
        return bool(validate(target)) and registrable_domain(target) == domain

    while queue:
        url = queue.popleft()
        if url in visited:
            continue
        visited.add(url)
        result = get(url, url_allowed=allowed)
        if not result.ok or 'html' not in result.content_type or result.content_hash in hashes:
            continue
        hashes.add(result.content_hash)
        objects = (page_identity(result.content, result.url)['objects'] if structured_entries is None
                   else list(structured_entries(result.content, result.url, validate)))
        links = []
        for link in html.extract(result.content, result.url)['links']:
            target = validate(urljoin(result.url, link['url']))
            if not target or target == url:
                continue
            if link['kind']=='next_page' or re.search(r'[?&]page=\d+|/page/\d+', target):
                if allowed(target) and target not in visited:
                    queue.append(target)
            elif link['kind'] not in ('image', 'image_notice', 'attachment'):
                links.append((target, link['text']))
        yield result.url, {'objects': objects, 'links': links}
