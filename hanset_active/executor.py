"""Task dispatcher and evidence pipeline with guarded page and search requests."""
import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit, urljoin, unquote
from bs4 import BeautifulSoup
from . import evaluator, gaps, labeling, venues
from .collect.safety import evidence_rejection
from .util.followups import portal_domains
from .db import deterministic_id
from .fetcher import FetchResult
from .util.documents import classify
from .util.urls import is_collect_denied, task_denial
from .discover import Discovery, directories, links, listings, mentions
from .discover.search import (Tavily, Nominatim, Wikipedia, Brave, DDGHtml,
                              DiscoveryDeferred, provider_retry_at)
from .search.tavily import ENDPOINT as TAVILY_ENDPOINT
from .extract import html, pdf, ocr, feed, sitemap, browser, fields
from .extract.validation import (active_validation, eligible_host, entities, generic_route,
                                 ownership, page_identity, page_matcher, with_aliases)
from .scheduler import enqueue
from .util.hashing import content_hash
from .util.pii import strip_pii
from .util.timeutil import kst_now
from .util.urls import registrable_domain, is_excluded

class BudgetExhausted(RuntimeError):
    pass

class TaskFailure(RuntimeError):
    def __init__(self, reason, *, terminal=False, retry_after=None):
        super().__init__(reason)
        self.terminal, self.retry_after = terminal, retry_after


def structure_signature(content, field_ids):
    """A comparable tag-path set plus field ids; persist its hash and tokens."""
    soup = BeautifulSoup(content, 'lxml')
    main = soup.select_one('main,article,[role="main"]') or soup.body or soup
    paths = set()
    for node in main.find_all(True):
        if node.name in ('script', 'style'): continue
        names = [node.name]
        for parent in node.parents:
            if parent is main: break
            if parent.name: names.append(parent.name)
        paths.add('/'.join(reversed(names)))
    tokens = sorted(paths | {'field:'+f for f in field_ids})
    return json.dumps({'hash': deterministic_id(tokens), 'tokens': tokens}, sort_keys=True)

class Executor:
    def __init__(self, fetcher, *, providers=None, max_requests=100, deadline=None):
        self.fetcher, self.db, self.clock = fetcher, fetcher.db, fetcher.clock
        self.deadline, self.max_requests = deadline, max_requests
        self.start_requests = self.db.execute('SELECT count(*) FROM request_log').fetchone()[0]
        self.run_id = None
        self.task = None
        self.facts_only = getattr(fetcher, 'facts_only', False) is True
        self.documents = {}
        from .source_revocations import denied
        query = 'SELECT structured,url,canonical_url,parent_url FROM extractions JOIN raw_documents USING(raw_id)'
        if self.facts_only:
            query += ' JOIN active_evidence_ready USING(raw_id)'
        for row in self.db.execute(query):
            saved = json.loads(row[0] or '{}').get('_active_page')
            if saved and not denied(self.db, saved.get('url'), *row[1:]):
                self.documents[saved['url']] = saved
        self.heartbeat = lambda: None
        self.context = Discovery(fetcher, getter=self.get, budget=max_requests,
                                 search_guard=self.search_allowed, on_search_dispatch=self.search_dispatch)
        self.providers = providers if providers is not None else [
            p(self.context.get, self.db, clock=self.clock, public_source=self.facts_only)
            for p in (Tavily, Nominatim, Wikipedia, Brave, DDGHtml)]
        for provider in self.providers:
            if isinstance(provider, Tavily):
                provider.context = self.context
                if self.facts_only:
                    provider.host_dir = fetcher.settings.data_dir
        self.context.providers=self.providers
        self._original_request = fetcher._request
        self._original_fetch = fetcher.fetch

    @property
    def requests(self):
        if self.facts_only and self.run_id:
            return self.db.execute('SELECT count(*) FROM request_log WHERE run_id=?', (self.run_id,)).fetchone()[0]
        return self.db.execute('SELECT count(*) FROM request_log').fetchone()[0] - self.start_requests

    def search_allowed(self):
        self.heartbeat()
        return self.requests<self.max_requests and (self.deadline is None or self.clock.monotonic()<self.deadline)

    def search_dispatch(self):
        # Only fixed, credential-free metadata crosses the private client boundary.
        with self.db:
            self.db.execute('INSERT INTO request_log(url,domain,ts,kind,bytes,run_id) VALUES (?,?,?,?,?,?)',
                (TAVILY_ENDPOINT,registrable_domain(TAVILY_ENDPOINT),kst_now(self.clock).isoformat(),'api',0,self.run_id))

    def guarded_request(self, *args, **kwargs):
        self.heartbeat()
        if self.requests >= self.max_requests or (self.deadline is not None and self.clock.monotonic() >= self.deadline):
            raise BudgetExhausted()
        previous = self.db.execute('SELECT coalesce(max(request_id),0) FROM request_log').fetchone()[0]
        try:
            return self._original_request(*args, **kwargs)
        finally:
            if self.run_id and not self.facts_only:
                with self.db:
                    self.db.execute('UPDATE request_log SET run_id=? WHERE request_id>?',(self.run_id,previous))

    def install(self):
        self.fetcher._request = self.guarded_request
        if self.facts_only:
            self.fetcher.run_id = self.run_id

    def close(self):
        self.fetcher._request = self._original_request
        if self.facts_only:
            self.fetcher.run_id = None

    def get(self, url, *, kind='body', **kwargs):
        task = self.task or {}
        from .source_revocations import denied
        if denied(self.db, url) or task_denial(self.db, task):
            return FetchResult('', 'denied', reason='source_policy')
        checkpoint_id = deterministic_id('fetched',task.get('task_id'),url)
        saved = self.db.execute('SELECT cursor FROM run_checkpoints WHERE checkpoint_id=?',(checkpoint_id,)).fetchone() if task.get('task_id') else None
        if saved:
            raw = self.db.execute('SELECT * FROM raw_documents WHERE raw_id=?',(saved[0],)).fetchone()
            if raw:
                identity_url = raw['canonical_url']
                effective_url = raw['url'] or identity_url
                if denied(self.db, identity_url, effective_url, raw['parent_url']):
                    return FetchResult('', 'denied', reason='source_policy')
                if (self.facts_only and (effective_url in self.documents or identity_url in self.documents)
                        and task.get('kind') not in ('search', 'directory')
                        and self.db.execute('SELECT 1 FROM active_evidence_ready WHERE raw_id=?', (saved[0],)).fetchone()):
                    return FetchResult(effective_url, 'ok', identity_url=identity_url)
                if not self.facts_only and raw['blob_path'] and Path(raw['blob_path']).is_file():
                    return FetchResult(effective_url,'ok',status=raw['http_status'],content=Path(raw['blob_path']).read_bytes(),
                        content_type=raw['content_type'],content_hash=raw['content_hash'],fetched_at=raw['fetched_at'],
                        fetch_method=raw['fetch_method'],identity_url=identity_url)
        result = self._original_fetch(url, kind=kind, _browser_shell=True,
            parent_url=task.get('parent_url'), task_id=task.get('task_id'),
            discovered_via=task.get('discovered_via'), **kwargs)
        # Browser subrequests are budgeted. A blocked or login response never
        # reaches this branch. Cheap trials skip the renderer when the HTML
        # already has text; an empty SPA shell still gets one render.
        trial = task.get('kind') == 'trial'
        if (result.outcome in ('ok', 'empty_body') and 'html' in result.content_type
                and (not trial or result.outcome == 'empty_body')
                and browser.needs_browser(result.content)):
            result = browser.fetch(self.fetcher, result.url)
        if result.ok:
            raw_id = self.process(result)
            if self.facts_only and raw_id is None:
                self.documents.pop(result.url, None)
            if raw_id and task.get('task_id'):
                with self.db:
                    self.db.execute('INSERT OR IGNORE INTO run_checkpoints(checkpoint_id,task_id,kind,cursor,updated_at) VALUES (?,?,?,?,?)',
                        (checkpoint_id,task['task_id'],'fetched:'+deterministic_id(url),raw_id,kst_now(self.clock).isoformat()))
        return result

    def _extract(self, result):
        ct, data, url = result.content_type, result.content, result.url
        if 'pdf' in ct: return pdf.extract(data, url)
        if ct.startswith('image/'):
            if not ocr.is_image_notice(data, filename=url, context=(self.task or {}).get('discovered_via', '')):
                return dict(extractor='ocr', extractor_version=ocr.VERSION, status='not_notice', text='')
            return ocr.extract(data, url)
        if 'json' in ct or 'rss' in ct or 'atom' in ct: return feed.extract(data, url)
        if 'xml' in ct:
            if re.search(rb'<(?:\w+:)?(?:sitemapindex|urlset)\b', data): return sitemap.extract(data, url)
            return feed.extract(data, url)
        document = (browser if result.fetch_method == 'browser' else html).extract(data, url)
        canonical = BeautifulSoup(data,'lxml').select_one('link[rel=canonical][href]')
        if canonical: document['canonical_url'] = urljoin(url,canonical['href'])
        return document

    def _directory_link(self, venue, page, detail):
        # Generic aggregators have no trusted adapter. Only follow a unique
        # labelled official link on an already attributed detail page.
        if detail:
            website = detail['website']
            via = 'directory:' + detail['directory_id']
        else:
            targets = {link['url'] for link in page.get('links', ())
                       if link['kind'] == 'external' and not link.get('navigation')
                       and re.fullmatch(r'(?:official )?(?:website|homepage)|(?:공식\s*)?홈페이지',
                                        link['text'], re.I)}
            if len(targets) != 1:
                return
            website = targets.pop()
            via = 'directory:detail'
        if (not website or not eligible_host(website, self.context.profile)
                or registrable_domain(website) in listings.known(self.db) | {registrable_domain(page['url'])}):
            return
        trial = self.context.candidate(website, text=venue['name'], via=via,
                                       parent_url=page['url'], low_prior=True)
        if trial:
            with self.db:
                self.db.execute('UPDATE tasks SET venue_id=? WHERE task_id=?', (venue['venue_id'], trial))

    def process(self, result):
        if (task_denial(self.db, self.task) or any(u and is_collect_denied(u)
                                                for u in (result.url, result.identity_url))):
            return
        doc = self._extract(result)
        verdict = classify(doc, result.url)
        if verdict['reason']:
            return
        text = strip_pii(doc.get('text', ''))
        if not self.facts_only and is_excluded(result.url, text, json.dumps(doc, ensure_ascii=False)):
            return
        task = self.task or {}
        unavailable = doc.get('status') in ('unavailable', 'not_notice')
        identity_url = result.identity_url or result.url
        domain = registrable_domain(result.url)
        now = kst_now(self.clock).isoformat()
        source = self.db.execute('SELECT * FROM sources WHERE domain=?', (domain,)).fetchone()
        source_id = source['source_id'] if source else deterministic_id(domain)
        raw_hash = result.content_hash or content_hash(result.content, result.content_type)
        if self.facts_only:
            # Keep legacy captures and observation IDs intact.
            raw_hash = deterministic_id('facts-only-v1', raw_hash)
        raw_id = deterministic_id(identity_url, raw_hash)
        # Legacy manual collection retains its existing storage format.
        blob, blob_path = b'', None
        if not self.facts_only:
            blob = text.encode() if ('pdf' in result.content_type or result.content_type.startswith('image/')) else strip_pii(result.content)
            blob_path = self.fetcher.settings.data_dir/'raw'/raw_hash[:2]/raw_hash
            blob_path.parent.mkdir(parents=True, exist_ok=True)
            if not blob_path.exists():
                temporary = blob_path.with_suffix('.tmp')
                temporary.write_bytes(blob)
                temporary.replace(blob_path)
        page = dict(doc, url=result.url, outcome='ok', unavailable=unavailable,
                    attachment=doc['extractor'] in ('pdf','ocr'), counterpart=bool(re.search(r'/en/|/ko/', result.url)))
        self.documents[result.url] = page
        eid = deterministic_id(raw_id, doc['extractor'], doc['extractor_version'])
        items = labeling.labels(text, content_type=result.content_type)
        page_type = items[0]['value']
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO raw_documents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (raw_id,result.url,identity_url,domain,result.fetched_at or now,result.status,result.content_type,raw_hash,len(blob),str(blob_path) if blob_path else None,source_id,task.get('parent_url'),task.get('task_id'),result.fetch_method,doc['extractor_version'],'ok'))
            self.db.execute('INSERT OR IGNORE INTO extractions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (eid,raw_id,doc['extractor'],doc['extractor_version'],page_type,doc.get('lang'),'' if self.facts_only else doc.get('title',''),content_hash(text),
                 '{}' if self.facts_only else json.dumps({**doc.get('structured',{}),'_active_page':page},ensure_ascii=False),
                 '[]' if self.facts_only else json.dumps(doc.get('mentions',[]),ensure_ascii=False),
                 '[]' if self.facts_only else json.dumps(doc.get('links',[]),ensure_ascii=False),
                 '[]' if self.facts_only else json.dumps(doc.get('dates',[])),
                 '[]' if self.facts_only else json.dumps(doc.get('amounts',[])),now))
        # A persisted raw insert is a safe crash boundary. The task remains leased.
        if self.fetcher.settings.testing:
            delay = float(os.environ.get('HANSET_ACTIVE_TEST_EXECUTOR_SLEEP', '0'))
            if delay: time.sleep(min(delay, 60))
        profile = self.context.profile
        listing = (listings.excluded(self.db, domain)
                   or listings.observe(self.db, result.url, doc, self.clock, profile=profile))
        aggregator = (listing or evaluator.is_aggregator(result.url, profile)
                      or bool(source and source['source_type'] == 'aggregator'))
        directory = (aggregator or domain in portal_domains(profile)
                     or bool(source and source['source_type'] == 'official_directory'))
        subjects = {e['name'] for e in entities(doc)}
        scoped = (verdict['document_kind'] not in ('event', 'listing') and doc['extractor'] not in ('sitemap', 'feed')
                  and not generic_route(result.url) and len(subjects) <= 1)
        directory_detail = None
        if scoped and doc['extractor'] in ('html', 'browser') and not re.search(
                r'/[A-Z]{2}N\d+/?$', urlsplit(result.url).path):
            directory_detail = directories.detail(result.content, result.url, profile)
        if directory_detail:
            website = directory_detail['website']
            if website and (not eligible_host(website, profile) or registrable_domain(website) in listings.known(self.db)):
                directory_detail['website'] = ''
            if (not page_identity(doc, result.url, directory_detail)
                    or re.search(r'\b(?:directory|listings?|search results)\b', directory_detail['name'], re.I)):
                directory_detail = None
        rejected_directory = bool(directory_detail and directory_detail['low_prior'] and
            evaluator.evaluate(result.url,[doc],venue_name=directory_detail['name'],profile=profile)['decision']!='registered')
        directory_venue = None
        if self.facts_only and directory_detail and any(
                evidence_rejection(directory_detail.get(key) or '') for key in ('name', 'website', 'address')):
            directory_detail = None
        if directory_detail and task.get('venue_id'):
            target = self.db.execute('SELECT * FROM venues WHERE venue_id=?', (task['venue_id'],)).fetchone()
            if not target or not page_identity(doc, result.url, with_aliases(self.db, target)):
                directory_detail = None
        if directory_detail and directory_detail['name'] and not rejected_directory:
            directory_venue = venues.upsert_venue(self.db,directory_detail['name'],website=directory_detail['website'],
                discovered_via='directory:'+directory_detail['directory_id'],clock=self.clock,
                context=(directory_detail.get('category','') or '')+' '+doc.get('title','')+' '+unquote(urlsplit(result.url).path))
            page['directory_address']=directory_detail['address']
        explicit = task.get('venue_id') or directory_venue
        matches = []
        owners = []
        if scoped:
            matches_page = page_matcher(doc, result.url)
            aliases = {}
            for vid, alias in self.db.execute('SELECT venue_id,alias FROM venue_aliases'):
                aliases.setdefault(vid, []).append(alias)
            for row in self.db.execute('SELECT * FROM venues'):
                candidate = dict(row, aliases=aliases.get(row['venue_id'], ()))
                if matches_page(candidate):
                    matches.append(candidate)
                    if len(matches) > 1:
                        break
                elif (page['attachment'] and not directory and not matches and len(owners) < 2
                      and ownership(result.url, candidate, profile=profile)):
                    owners.append(candidate)
        # A nameless price sheet may inherit one verified host owner. Never
        # let a task hint resolve ambiguity or override a named subject.
        owned_attachment = not matches and len(owners) == 1
        if owned_attachment:
            matches = owners
        venue = matches[0] if len(matches) == 1 else None
        if explicit and venue and venue['venue_id'] != explicit:
            venue = None
        if directory and venue and not page['attachment'] and not rejected_directory:
            self._directory_link(venue, page, directory_detail)
        name = venue['name'] if venue else ''
        if (scoped and not matches and not explicit and not directory and not page['attachment']
                and page_type != 'directory_listing' and eligible_host(result.url, profile)
                and not self.db.execute('SELECT 1 FROM venues WHERE domains LIKE ?', ('%"' + domain + '"%',)).fetchone()):
            proposed = next(iter(subjects), doc.get('title', '').split('|')[0].strip())
            if (subjects or re.search(r'sauna|spa|사우나|찜질방|CrossFit|HYROX', proposed, re.I)) and ownership(
                    result.url, {'name': proposed}, profile=profile):
                name = proposed
        if (not source or source['state'] not in ('registered','deprioritized','inaccessible')
                or (aggregator and source['state'] == 'registered')
                or (name and source['state']=='deprioritized' and source['reason']=='rule_scores')):
            old_texts = [] if self.facts_only or directory else [(r['domain'], Path(r['blob_path']).read_text(errors='replace')) for r in self.db.execute('SELECT domain,blob_path FROM raw_documents WHERE domain<>?',(domain,)) if r['blob_path'] and Path(r['blob_path']).is_file()]
            scores = evaluator.evaluate(result.url,[doc],venue_name=name,venue=venue,listing=aggregator,existing_texts=old_texts, profile=profile,
                seed_domains=[r[0] for r in self.db.execute('SELECT domain FROM seed_domains')])
            with self.db:
                self.db.execute('INSERT INTO sources(source_id,domain,url,state,reason,quality,first_seen_at,last_seen_at) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(domain) DO UPDATE SET state=excluded.state,reason=excluded.reason,quality=excluded.quality,last_seen_at=excluded.last_seen_at',
                    (source_id,domain,identity_url,scores['decision'],scores['reason'],scores['total'],now,now))
                self.db.execute('INSERT OR IGNORE INTO source_trials VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                    (deterministic_id(source_id,identity_url),source_id,identity_url,*(scores[k] for k in ('relevance','novelty','extractability','original','total','decision','reason')),now))
            source = self.db.execute('SELECT * FROM sources WHERE domain=?',(domain,)).fetchone()
        if rejected_directory:
            return None if self.facts_only else raw_id
        if (name and venue is None and not directory_detail and source['reason'] != 'copy'
                and evaluator.evaluate(result.url, [doc], venue_name=name, profile=profile)['original']
                and (not self.facts_only or not evidence_rejection(name))):
            vid = venues.upsert_venue(self.db,name,website=result.url,discovered_via=task.get('discovered_via',''),clock=self.clock,context=doc.get('title',''))
            if vid:
                venue = with_aliases(self.db, self.db.execute(
                    'SELECT * FROM venues WHERE venue_id=?', (vid,)).fetchone())
        original = venue and not directory and source['reason'] != 'copy' and evaluator.evaluate(
            result.url, [doc], venue_name=name, venue=venue, profile=profile)['original']
        source_type = ('attachment' if page['attachment'] else
                       'official_directory' if directory_detail else
                       'aggregator' if directory else 'own_site' if original else 'third_party')
        if directory or source_type == 'own_site':
            classification = 'aggregator' if directory and page['attachment'] else source_type
            if classification == 'own_site':
                from .collect.source_metrics import count
                count('own_site', result.url, invalid=directory)
            with self.db:
                self.db.execute('UPDATE sources SET source_type=? WHERE domain=?', (classification, domain))
        labeling.store_labels(self.db,raw_id,eid,labeling.labels(text,source_type=source_type,content_type=result.content_type,
            ocr_confidence=doc.get('mean_confidence')),self.clock)
        evidence = fields.extract_document(doc)
        if directory_detail:
            for field in ('name','address','website'):
                value=directory_detail[field]
                if value:
                    evidence.append(dict(field=field,value=value,unit=None,quote=value[:240],locator={'selector':'directory:'+field},
                        rule_id='directory.'+field+'.v1',extractor_version='1.0.0',ambiguous=False))
        if venue:
            for item in evidence:
                validation = active_validation(item, doc, result.url, result.content_type, venue,
                                               owned_attachment=owned_attachment, profile=profile)
                if validation['reason'] in ('roundup_other_section', 'off_topic_page'):
                    continue
                if self.facts_only:
                    item = self.validate_observation(item, validation)
                    if item is None:
                        continue
                elif validation['reason']:
                    item = dict(item, ambiguous=True)
                oid = labeling.store_observation(self.db,venue['venue_key'],item,source_url=result.url,source_type=source_type,
                    raw_id=raw_id,extraction_id=eid,clock=self.clock,own_domain=venue['website'])
                if source_type == 'own_site' and not item.get('ambiguous'):
                    venues.apply_observation(self.db,venue['venue_id'],oid,clock=self.clock,profile=profile)
            gaps.ensure_gaps(self.db,venue['venue_id'],clock=self.clock)
            if directory_detail:
                from .discover.reverse import followups
                for gap in self.db.execute('SELECT * FROM gaps WHERE venue_id=?',(venue['venue_id'],)).fetchall():
                    for strategy in ('site_links','lang_counterpart','attachments','images'):
                        for tid in followups(self.db,venue,gap['field'],[page],strategy=strategy,clock=self.clock):
                            gaps.record_attempt(self.db,gap['gap_id'],strategy,task_id=tid,url=tid,state='pending',clock=self.clock)
        if doc['extractor'] in ('html','browser'):
            self.check_structure(source_id,urlsplit(identity_url).path or '/',raw_id,result.content,{e['field'] for e in evidence},page)
        state = 'deprioritized' if directory else source['state']
        if state == 'registered' and not directory_detail:
            links.discover(self.context,doc,parent_url=result.url,venue_id=venue['venue_id'] if venue else None,depth=task.get('depth',0),source_state=state)
            mentions.discover(self.context,doc,parent_url=result.url,depth=task.get('depth',0))
            # Sitemap adapters own filtering and their directory-wide cap.
            # Never register unfiltered entries while persisting the XML.
            for item in ([] if doc['extractor']=='sitemap' else doc.get('entries',[]) + doc.get('items',[])):
                target = item.get('url') or item.get('link')
                if target: self.context.candidate(urljoin(result.url,target),text=str(item),via=doc['extractor'],parent_url=result.url,low_prior=True)
        elif venue:
            links.discover(self.context,doc,parent_url=result.url,venue_id=venue['venue_id'],source_state='deprioritized' if directory_detail else state)
        page['venue_id'] = venue['venue_id'] if venue else None
        stored = self.checkpoint_page(page) if self.facts_only else page
        self.documents[result.url] = stored
        with self.db:
            self.db.execute('UPDATE extractions SET structured=? WHERE extraction_id=?',
                (json.dumps({**({} if self.facts_only else doc.get('structured',{})),
                             '_active_page': stored}, ensure_ascii=False),eid))
        if venue:
            self.update_gaps(venue['venue_id'])
            if page.get('needs_extractor_review'):
                with self.db:
                    self.db.execute("UPDATE gaps SET reason='needs_extractor_review' WHERE venue_id=?",(venue['venue_id'],))
        if self.facts_only:
            with self.db:
                self.db.execute('INSERT OR IGNORE INTO active_evidence_ready VALUES (?,?)',
                                (raw_id, kst_now(self.clock).isoformat()))
        return raw_id

    def validate_observation(self, item, validation):
        if evidence_rejection(json.dumps(item['value'], ensure_ascii=False)) or evidence_rejection(item['quote']):
            return None
        return {**item, 'quote': '', 'ambiguous': item['ambiguous'] or bool(validation['reason']),
                'locator': {'validation': validation}}

    def checkpoint_page(self, page):
        from .config import load_profile

        checkpoint = {key: page[key] for key in ('url', 'outcome', 'unavailable', 'attachment', 'counterpart',
                                                 'needs_extractor_review', 'venue_id') if key in page}
        text = page.get('text', '')
        checkpoint['facts_only'] = True
        checkpoint['field_mentions'], checkpoint['field_cues'] = [], []
        configs = load_profile()['fields']
        for field in configs:
            keywords = field['keywords_ko'] + field['keywords_en']
            if any(keyword.casefold() in text.casefold() for keyword in keywords):
                checkpoint['field_mentions'].append(field['id'])
            if any(re.search(re.escape(k) + r'.{0,120}(?:\d|yes|no|있|없|가능|불가)', text, re.I | re.S) for k in keywords):
                checkpoint['field_cues'].append(field['id'])
        checkpoint['links'] = []
        for link in page.get('links', ()):
            if self.fetcher._reason_denied(link['url']) or self.fetcher._unsafe_public_url(link['url'], 'body'):
                continue
            label = link.get('text', '').casefold()
            match = [field['id'] for field in configs
                     if any(k.casefold() in label for k in field['keywords_ko'] + field['keywords_en'])]
            checkpoint['links'].append({
                'url': link['url'], 'kind': link['kind'], 'fields': match,
                'hreflang': bool(link.get('hreflang'))})
        return checkpoint

    def check_structure(self, source_id, page_type, raw_id, content, field_ids, page):
        signature = structure_signature(content,field_ids)
        old = self.db.execute('SELECT * FROM structure_baselines WHERE source_id=? AND page_type=?',(source_id,page_type)).fetchone()
        now = kst_now(self.clock).isoformat()
        with self.db:
            if old:
                a,b = set(json.loads(old['signature'])['tokens']), set(json.loads(signature)['tokens'])
                similarity = len(a&b)/max(1,len(a|b))
                if (json.loads(old['field_ids']) and not field_ids) or similarity < .5:
                    page['needs_extractor_review'] = True
                    self.db.execute('INSERT OR IGNORE INTO structure_alerts VALUES (?,?,?,?,?,?,?,?,?)',
                        (deterministic_id(source_id,page_type,raw_id),source_id,page_type,raw_id,old['signature'],signature,similarity,'needs_extractor_review',now))
                    self.db.execute("UPDATE sources SET reason='needs_extractor_review' WHERE source_id=?",(source_id,))
                    return
            self.db.execute('INSERT INTO structure_baselines VALUES (?,?,?,?,?,?) ON CONFLICT(source_id,page_type) DO UPDATE SET signature=excluded.signature,field_ids=excluded.field_ids,updated_at=excluded.updated_at',
                (deterministic_id(source_id,page_type),source_id,page_type,signature,json.dumps(sorted(field_ids)),now))

    def update_gaps(self, venue_id, *, terminal=False):
        venue = self.db.execute('SELECT domains FROM venues WHERE venue_id=?',(venue_id,)).fetchone()
        domains = json.loads(venue[0] or '[]')
        excluded = portal_domains(self.context.profile) | listings.known(self.db)
        allowed = set(domains) - excluded
        pages = [p for p in self.documents.values() if registrable_domain(p['url']) in allowed
                 and p.get('venue_id') == venue_id]
        for gap in self.db.execute('SELECT * FROM gaps WHERE venue_id=?',(venue_id,)).fetchall():
            for _ in range(6):
                if gaps.resolve(self.db,gap['gap_id'],pages,clock=self.clock,profile=self.context.profile) != 'open': break
                new = gaps.advance(self.db,gap['gap_id'],pages,clock=self.clock)
                if new: break
            exhausted = terminal or self.db.execute("SELECT count(DISTINCT strategy) FROM gap_attempts WHERE gap_id=? AND state!='pending'",(gap['gap_id'],)).fetchone()[0] == 6
            gaps.resolve(self.db,gap['gap_id'],pages,exhausted=exhausted,clock=self.clock,profile=self.context.profile)

    def execute(self, task):
        if task_denial(self.db, task):
            raise TaskFailure('denied', terminal=True)
        self.task = dict(task)
        self.context.task_id=task['task_id']
        payload = json.loads(task.get('payload') or '{}')
        kind = task.get('kind') or 'fetch'
        if kind == 'search' or (kind == 'directory' and 'query' in payload):
            completed=False
            selected=[p for p in self.providers if not payload.get('provider') or payload['provider']==p.name]
            for provider in selected:
                for hit in provider.search(payload.get('query',''),payload.get('lang','ko'),10):
                    self.context.candidate(hit.url,text=hit.title+' '+hit.snippet,name=hit.name,website=hit.website,
                        depth=task.get('depth',0),via='search:'+provider.name,parent_task_id=task['task_id'],low_prior=bool(hit.extra.get('low_prior')))
                completed=completed or getattr(provider,'completed',True)
                if completed and (not self.context.remaining or not self.search_allowed()): break
            if not completed:
                if not self.context.remaining or not self.search_allowed(): raise BudgetExhausted()
                raise DiscoveryDeferred(next_at=provider_retry_at(self.db,[p.name for p in selected],clock=self.clock))
        elif kind == 'directory':
            try:
                directories.discover(self.context,payload)
            except DiscoveryDeferred as error:
                if str(error)=='tavily_run_limit' or not self.context.remaining or not self.search_allowed():
                    raise BudgetExhausted() from None
                raise
        else:
            result = self.get(task['url'])
            if result is None or result.outcome == 'cap_reached': raise BudgetExhausted()
            if not result.ok:
                self.documents[task['url']] = dict(url=task['url'],outcome=result.outcome,text='')
                for row in self.db.execute('SELECT DISTINCT venue_id FROM gaps').fetchall(): self.update_gaps(row[0], terminal=result.outcome in ('blocked','login_wall','robots_disallowed'))
                if result.reason == 'excluded': return
                if result.reason == 'browser unavailable':
                    raise TaskFailure('browser unavailable')
                terminal = result.outcome in ('blocked','login_wall','robots_disallowed','denied')
                raise TaskFailure(result.outcome,terminal=terminal,retry_after=result.retry_after)
            if (result.url not in self.documents and result.identity_url not in self.documents
                    and result.reason != 'excluded'): return
        with self.db:
            self.db.execute("UPDATE gap_attempts SET state='done' WHERE task_id=?",(task['task_id'],))
        for row in self.db.execute('SELECT DISTINCT venue_id FROM gaps').fetchall(): self.update_gaps(row[0])
