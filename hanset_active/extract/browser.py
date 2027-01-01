"""Lazy browser fallback; all requests remain behind Fetcher policy."""
import re
from bs4 import BeautifulSoup
from .html import extract as extract_html
from ..fetcher import FetchResult, detect_outcome, USER_AGENT
from ..util.pii import strip_pii
from ..util.hashing import content_hash
from ..util.source_policy import collection_denial
from ..util.urls import canonicalize, deny_category, is_excluded
from ..util.timeutil import kst_now
from ..web_proxy import HEAVY_RESOURCES
NAME='browser'
VERSION='1.0.0'
# Outcomes that must still discard the render. Transport failures of a
# stylesheet, script, font, image, or other subresource are not in this set.
_POLICY_OUTCOMES=frozenset({'denied','robots_disallowed','blocked','login_wall','cap_reached'})

def _document_request(request):
    return bool(request.is_navigation_request() or getattr(request,'resource_type','')=='document')

def _drop_request(route):
    """Abort one subrequest, or fulfill it empty when abort is unavailable."""
    try:
        route.abort()
        return
    except Exception:
        pass
    try:
        route.fulfill(status=200,body=b'',headers={'Content-Type':'text/plain'})
    except Exception:
        pass

def needs_browser(html: str | bytes) -> bool:
    if detect_outcome(html.encode() if isinstance(html,str) else html,'text/html',200) in ('blocked','login_wall'):
        return False
    soup=BeautifulSoup(html,'lxml')
    markers=soup.select_one('#app,#root,#__next,#__nuxt,[data-reactroot]')
    return len(extract_html(html)['text'])<200 and bool(markers or soup.select('script[src]'))

def fetch(fetcher, url: str) -> FetchResult:
    """Render a permitted app shell; subrequests use guarded HTTP, no socket bypass.

    Playwright is optional. Redirects, documents, and subresources go through the
    same limiter, robots check, and budget. A failed stylesheet, script, font,
    image, or other aux response is dropped for that request only. Navigation and
    document failures still abort the render, as do policy denials (a non-GET
    document, denylist, robots, block, login, or a budget cap). WebSocket
    connections are disabled. There is no socket bypass.
    """
    if collection_denial(url):
        return FetchResult('', 'denied', reason='deny_pattern', fetch_method=NAME)
    url=canonicalize(url)
    if fetcher._revoked(url) or fetcher._reason_denied(url):
        return FetchResult(strip_pii(url),'denied',reason='denied host',fetch_method=NAME)
    stopped, retry_after = fetcher._stopped_reason(url)
    if stopped:
        return FetchResult(strip_pii(url), 'blocked', reason=stopped, retry_after=retry_after, fetch_method=NAME)
    allowed,reason=fetcher._robots_allowed(url)
    if not allowed:
        return FetchResult(strip_pii(url),reason,fetch_method=NAME)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return FetchResult(strip_pii(url),'error',reason='browser unavailable',fetch_method=NAME)
    failure=[]
    documents = {url}
    with sync_playwright() as p:
        proxy = fetcher.egress.request_proxy()
        try:
            if proxy:
                from ..web_proxy import browser_server
                # Defense in depth: every request is also routed through Fetcher.
                browser=p.chromium.launch(headless=True,proxy={'server':browser_server(proxy)})
            else:
                browser=p.chromium.launch(headless=True)
        except Exception:
            # Fixed reason only; never store the Playwright message or cache path.
            return FetchResult(strip_pii(url),'error',reason='browser unavailable',fetch_method=NAME)
        try:
            try:
                context=browser.new_context(user_agent=USER_AGENT,service_workers='block')
            except Exception:
                return FetchResult(strip_pii(url),'error',reason='browser unavailable',fetch_method=NAME)
            def route_request(route):
                request=route.request
                if failure:
                    _drop_request(route)
                    return
                document=_document_request(request)
                if (not document and getattr(request, 'resource_type', '') in HEAVY_RESOURCES
                        and (proxy or getattr(fetcher, 'facts_only', False))):
                    # Images, fonts, and media never cross the metered proxy.
                    _drop_request(route); return
                veto = collection_denial(request.url, rendering=not document)
                if request.method!='GET' or veto:
                    if document or veto in ('denied_host', 'invalid_url'):
                        failure.append('denied')
                    _drop_request(route); return
                # Images stay on the body budget. Other subresources stay aux.
                kind_body=document or getattr(request,'resource_type','')=='image'
                try:
                    r=fetcher.fetch(request.url,kind='body' if kind_body else 'browser_aux',_browser_shell=request.is_navigation_request())
                except Exception:
                    if document: failure.append('denied')
                    _drop_request(route); return
                main = document and getattr(request, 'frame', None) == getattr(page, 'main_frame', None)
                if main and r.url:
                    documents.update((request.url, r.url))
                shell=document and r.outcome=='empty_body' and r.content and needs_browser(r.content)
                if not r.ok and not shell:
                    if main and r.url != url and r.outcome in ('blocked', 'login_wall') and not fetcher._stopped_reason(url)[0]:
                        fetcher._refuse(url, r.outcome)
                    if document or (r.outcome in _POLICY_OUTCOMES and r.reason != 'deny_pattern'): failure.append(r.outcome or 'error')
                    _drop_request(route); return
                try:
                    route.fulfill(status=r.status or 200,body=r.content,headers={'Content-Type':r.content_type})
                except Exception:
                    if document: failure.append('error')
                    else: _drop_request(route)
            context.route('**/*',route_request)
            # Newer Playwright supports explicit WebSocket routing; older versions
            # cannot provide the required network guarantee and are not used.
            if not hasattr(context,'route_web_socket'):
                return FetchResult(strip_pii(url),'error',reason='browser lacks socket guard',fetch_method=NAME)
            context.route_web_socket('**/*',lambda ws: ws.close())
            page=context.new_page()
            try:
                page.goto(url,wait_until='networkidle',timeout=15000)
                body=strip_pii(page.content()).encode()
            except Exception:
                return FetchResult(strip_pii(url),failure[0] if failure else 'error',reason='render failed',fetch_method=NAME)
            if failure:
                return FetchResult(strip_pii(url),failure[0],fetch_method=NAME)
            final = getattr(page, 'url', None) or url
            outcome=detect_outcome(body,'text/html',200)
            if outcome in ('blocked', 'login_wall'):
                for resource in documents | {final}:
                    if not collection_denial(resource):
                        fetcher._refuse(resource, outcome)
            elif collection_denial(final) or fetcher._revoked(final) or (not getattr(fetcher, 'public_scope', False) and is_excluded(body.decode())):
                return FetchResult('', 'denied', reason='excluded', fetch_method=NAME)
            elif outcome == 'ok':
                from ..util.documents import html_verdict
                if veto := html_verdict(body, final)['reason']:
                    from ..source_revocations import record
                    from ..collect.source_metrics import count
                    count('response_denied')
                    record(fetcher.host_policy.db, (url, final), veto)
                    return FetchResult('', 'denied', denial_code=veto, fetch_method=NAME)
            return FetchResult(strip_pii(url),outcome,status=200,content=body if outcome=='ok' else b'',content_type='text/html',content_hash=content_hash(body,'text/html') if outcome=='ok' else '',fetch_method=NAME,fetched_at=kst_now(fetcher.clock).isoformat())
        finally:
            browser.close()

def extract(html: str | bytes, url: str = '') -> dict:
    result=extract_html(html,url)
    result.update(extractor=NAME,extractor_version=VERSION)
    return result
