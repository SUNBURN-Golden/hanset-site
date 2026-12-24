"""Child process entrypoint: driver AND Chromium live in an empty network namespace.

Only the parent can fetch. stdin/stdout is a bounded, single-job response protocol.
"""
import base64
import json
import os
from pathlib import Path
import socket
import fcntl
import struct
import subprocess
import sys
import tempfile
from .config import Rejected
from .network_gate import WALL, REDIRECT_STATUSES
from .privacy_filter import text

PHASE = 'isolation'

EXTRACT = r'''pattern => {
  // Inspect the same DOM snapshot as extraction. No control values or wall text leave the page.
  const wall = new RegExp(pattern, 'i');
  const parts = [document.title];
  let size = document.title.length, nodes = 0;
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
  for (let node; (node = walker.nextNode());) {
    if (++nodes > 100000) throw new Error('screen_limit');
    const isText = node.nodeType === Node.TEXT_NODE;
    if (!isText && !node.matches('input[type=password]')) continue;
    const el = isText ? node.parentElement : node;
    if (el.closest('script,style,template,noscript,iframe,textarea,[hidden],[aria-hidden="true" i]')) continue;
    if (!el.checkVisibility({visibilityProperty:true,opacityProperty:true})) continue;
    if (!isText) return {blocked:true};
    if ((size += node.length) > 2000000) throw new Error('screen_limit');
    parts.push(node.data);
  }
  if ([' ', ''].some(sep => wall.test(parts.join(sep).replace(/\s+/g,' ').trim()))) return {blocked:true};

  const inert = new Set(['template', 'noscript', 'script', 'style', 'textarea', 'title', 'iframe']);
  const blocked = new Set([...inert, 'svg', 'nav', 'header', 'footer', 'form', 'input', 'select',
    'option', 'optgroup', 'button', 'fieldset', 'legend', 'label', 'datalist', 'output']);
  function hiddenStyle(css) {
    // Match MinimalHTML even when a later declaration overrides the hiding rule.
    return css.replace(/\/\*[\s\S]*?\*\//g, '').toLowerCase().split(';').some(rule => {
      const colon = rule.indexOf(':');
      if (colon < 0) return false;
      const key = rule.slice(0, colon).trim();
      const value = rule.slice(colon + 1).replace(/\s+/g, '').replace(/!important$/, '');
      return (key === 'display' && value === 'none') ||
        (key === 'visibility' && ['hidden', 'collapse'].includes(value));
    });
  }
  function restricted(el) {
    const attr = name => el.getAttribute(name) || '';
    return el.hasAttribute('hidden') || el.hasAttribute('contenteditable') ||
      attr('aria-hidden').trim().toLowerCase() === 'true' ||
      /private|profile|message|comment|chat/i.test(attr('id') + ' ' + attr('class')) ||
      hiddenStyle(attr('style'));
  }
  function excluded(el) {
    if (blocked.has(el.localName) || restricted(el)) return true;
    const style = getComputedStyle(el);
    return style.display === 'none' || ['hidden', 'collapse'].includes(style.visibility);
  }
  function documentTitle() {
    // Head metadata has no layout. Only explicit restrictions apply.
    for (let el = document.head; el; el = el.parentElement) {
      if (restricted(el)) return '';
    }
    for (const el of document.head?.children || []) {
      if (el.localName === 'title' && !restricted(el)) return el.textContent;
    }
    return '';
  }

  const region = Array.from(document.querySelectorAll('main, article')).find(candidate => {
    for (let el = candidate.parentElement; el; el = el.parentElement) {
      if (inert.has(el.localName)) return false;
    }
    return true;
  });
  if (!region) throw Error('missing_minimal_region');
  for (let el = region; el; el = el.parentElement) {
    if (excluded(el)) throw Error('private_region');
  }
  if (!region.getClientRects().length) throw Error('private_region');

  // Snapshot both lists before pruning. Only connected originals have computed styles.
  const copy = region.cloneNode(true);
  const originals = region.querySelectorAll('*');
  const clones = copy.querySelectorAll('*');
  for (let i = 0; i < originals.length; i++) {
    if (excluded(originals[i])) clones[i].remove();
  }
  return {title:documentTitle().slice(0,240),excerpt:copy.textContent.slice(0,24000),locator:region.localName,url:location.href};
}'''


def send(value):
    sys.stdout.write(json.dumps(value) + '\n')
    sys.stdout.flush()


def receive():
    line = sys.stdin.buffer.readline(3000000)
    if not line or len(line) >= 3000000:
        raise Rejected('ipc_failure')
    return json.loads(line)


def isolation_check():
    # Fresh unshare --net has only a DOWN loopback and no routes, including IPv6.
    interfaces = {line.split(':')[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:]}
    if interfaces != {'lo'}:
        raise Rejected('network_isolation_missing')
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        flags = struct.unpack_from('H', fcntl.ioctl(probe, 0x8913, struct.pack('256s', b'lo')), 16)[0]
        if flags & 1:
            raise Rejected('loopback_must_be_down')
    if len(Path('/proc/net/route').read_text().splitlines()) > 1 or Path('/proc/net/if_inet6').read_text().strip():
        raise Rejected('network_routes_present')
    for family, address in ((socket.AF_INET, ('127.0.0.1', 9)), (socket.AF_INET6, ('::1', 9))):
        with socket.socket(family) as s:
            s.settimeout(.2)
            if s.connect_ex(address) == 0:
                raise Rejected('isolation_probe_failed')


async def extract(config):
    global PHASE
    import asyncio
    from playwright.async_api import async_playwright
    ipc_lock = asyncio.Lock()
    PHASE = 'driver'
    async with async_playwright() as p:
        PHASE = 'launch'
        browser = await p.chromium.launch(headless=True, timeout=15000, args=[
            '--no-sandbox', '--disable-quic', '--disable-background-networking',
            '--disable-component-update', '--disable-sync', '--no-first-run',
            '--disable-extensions', '--disable-features=WebRtcHideLocalIpsWithMdns',
            '--force-webrtc-ip-handling-policy=disable_non_proxied_udp', '--disable-breakpad'])
        context = await browser.new_context(service_workers='block', accept_downloads=False,
                                            permissions=[], java_script_enabled=True)
        PHASE = 'context'
        async def close_websocket(route):
            await route.close()
        await context.route_web_socket('**/*', close_websocket)
        page = await context.new_page()
        blocked_navigation = False
        sequence = 0
        latest = finished = None

        def on_finished(request):
            nonlocal finished
            if request == latest:
                finished = request

        def on_failed(request):
            nonlocal blocked_navigation
            if request == latest:
                blocked_navigation = True

        page.on('requestfinished', on_finished)
        page.on('requestfailed', on_failed)

        async def route_request(route):
            nonlocal blocked_navigation, sequence, latest
            request = route.request
            navigation = request.is_navigation_request()
            try:
                if request.frame.page != page or request.frame != page.main_frame:
                    await route.abort()
                    return
                if navigation != (request.resource_type == 'document'):
                    raise Rejected('invalid_navigation')
                if navigation:
                    sequence += 1
                    latest = request
                identifier = sequence if navigation else None
                async with ipc_lock:
                    send({'type': 'request', 'url': request.url, 'method': request.method,
                          'resource_type': request.resource_type, 'navigation': identifier})
                    response = await asyncio.to_thread(receive)
                if response.get('type') != 'response' or response.get('navigation') != identifier:
                    if navigation:
                        blocked_navigation = True
                    await route.abort()
                    return
                if navigation and response['status'] in REDIRECT_STATUSES:
                    # Chromium can follow a fulfilled 3xx without another route event.
                    # Start a fresh intercepted navigation with no source content.
                    target = json.dumps(response['headers']['location']).replace('<', r'\u003c')
                    await route.fulfill(content_type='text/html', body=f'<script>location.replace({target})</script>')
                    return
                if navigation and response['status'] != 200:
                    raise Rejected('http_status')
                await route.fulfill(status=response['status'], headers=response['headers'],
                                    body=base64.b64decode(response['body']))
            except Exception:
                if navigation:
                    blocked_navigation = True
                try: await route.abort()
                except Exception: pass
        # Popup requests may have no frame yet. Abort them at context scope,
        # keeping their failures separate from the tracked page's navigations.
        await context.route('**/*', lambda route: route.abort())
        await page.route('**/*', route_request)
        page.on('dialog', lambda dialog: asyncio.create_task(dialog.dismiss()))
        PHASE = 'navigation'
        initial = await page.goto(config['url'], wait_until='commit', timeout=45000)
        if initial is None or initial.status != 200:
            raise Rejected('navigation_failed')
        while True:
            snapshot = sequence
            await page.wait_for_load_state('domcontentloaded')
            await page.wait_for_timeout(config.get('settle_ms', 500))
            if snapshot == sequence:
                break
        if blocked_navigation or latest is None or finished != latest:
            raise Rejected('navigation_denied')
        PHASE = 'extraction'
        raw = await page.evaluate(EXTRACT, WALL.pattern)
        if blocked_navigation or snapshot != sequence:
            raise Rejected('navigation_failed')
        if raw.get('blocked'):
            send({'type': 'refusal', 'reason': 'blocked_page', 'navigation': snapshot})
            raise Rejected('blocked_page')
        result = {'title': text(raw['title'])[:240], 'excerpt': text(raw['excerpt'])[:2000],
                  'locator': raw['locator'], 'facts': [], 'published_at': None,
                  'document_key': config['document_id'], 'final_url': raw['url']}
        if not result['excerpt']:
            raise Rejected('empty_region')
        await context.close()
        await browser.close()
        if blocked_navigation or snapshot != sequence:
            raise Rejected('navigation_failed')
    return result, snapshot


def main():
    try:
        isolation_check()
        # Original bytes, Chromium profiles and temporary driver artifacts stay in RAM.
        subprocess.run(['mount', '-t', 'tmpfs', '-o', 'size=256m,mode=1777', 'tmpfs', '/tmp'],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.environ['TMPDIR'] = '/tmp'
        for key in ('HOME', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME'):
            Path(os.environ[key]).mkdir(mode=0o700, parents=True, exist_ok=True)
        import asyncio
        result, sequence = asyncio.run(extract(receive()))
        send({'type': 'result', 'data': result, 'navigation': sequence})
    except BaseException as exc:
        send({'type': 'error', 'reason': 'browser_extraction_failed', 'error_type': type(exc).__name__, 'phase': PHASE})
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
