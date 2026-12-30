"""Only host-side outbound path. DNS-pinned TLS, no proxies/cookies/automatic redirects."""
import email.utils
import http.client
import ipaddress
import socket
import ssl
import threading
import time
import uuid
import re
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit, urljoin
from hanset_active.crawl_policy import KoreanNewsRobots, is_korean_news
from hanset_active.locks import host_lock
from .config import Rejected, collection_url, policy_for
from .leases import current
from .privacy_filter import text

USER_AGENT = 'HANSET-Collector/1.0 (+mailto:hanset@soulbound.co.kr)'
ROBOTS_TTL = 86400
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
ROBOTS_DIRECTIVE = re.compile(r'^\s*(?:user-agent|allow|disallow|crawl-delay)\s*:', re.I)

HTML_TYPES = ('text/html', 'application/xhtml+xml')
ALLOWED_TYPES = (*HTML_TYPES, 'application/json', 'application/xml',
                 'text/xml', 'application/rss+xml', 'application/atom+xml', 'text/plain',
                 'application/javascript', 'text/javascript', 'text/css')
TRANSITION_NETWORKS = tuple(ipaddress.ip_network(n) for n in
                            ('64:ff9b::/96', '2002::/16', '2001::/32'))

REFUSAL_STATUSES = (202, 401, 402, 403, 407, 429, 451)
# Also used by the isolated renderer. Keep the expression compatible with JS.
WALL = re.compile(
    r'access (?:(?:is|has been) )?(?:denied|restricted|blocked)|restricted access|request (?:blocked|denied)|'
    r'you (?:have been|are) blocked|you do not have permission to access|'
    r'(?:sign[ -]in|log ?in) (?:is )?(?:required|to (?:continue|view|read|access))|'
    r'(?:please|must|need to) (?:sign in|log ?in)|authentication required|'
    r'paywall|subscribers?[ -]only|only (?:available )?to subscribers|'
    r'(?:paid |active )?subscription (?:is )?required|subscribe (?:now )?to (?:read|continue|access|view|unlock)|'
    r'(?:verify|confirm|prove) (?:that )?you(?: are|[’\x27]re) (?:a human|human|not a (?:robot|bot))|'
    r'human verification|(?:complete|solve|enter|pass) (?:the |this |a )?(?:re)?captcha|'
    r'captcha (?:is )?required|checking (?:your|the) browser|browser check|security check|^captcha$|'
    r'^just a moment(?:[. …]|$)|select all (?:squares|images) (?:with|containing)|bot challenge|'
    r'(?:접근|접속)\s*(?:이|을)?\s*(?:차단|제한|거부)|'
    r'로그인\s*(?:이\s*필요|필요|필수|후\s*(?:이용|열람|확인|접속|계속)|해\s*주세요|하세요)|'
    r'(?:보안\s*(?:문자|코드)|자동\s*입력\s*방지|캡차).{0,24}입력|'
    r'로봇이\s*아(?:님|닌).{0,24}확인|사람인지\s*확인|브라우저를?\s*확인\s*중|'
    r'구독하시면.{0,24}(?:읽|볼 수)|구독\s*(?:자\s*(?:전용|만)|이\s*필요|후\s*(?:열람|이용))|유료\s*(?:회원|구독자)\s*전용', re.I)


class BlockScreen(HTMLParser):
    """Scan instructions, including form labels, without reading control values."""
    def __init__(self):
        super().__init__()
        # MinimalHTML imports this gate for collect(). Reuse its inline visibility rules.
        from .fetcher import MinimalHTML
        self.visibility = MinimalHTML
        self.stack = []
        self.parts = []
        self.password_input = False

    def handle_starttag(self, tag, attrs):
        a = {k: v or '' for k, v in attrs if k in ('hidden', 'aria-hidden', 'style', 'type')}
        hidden = (bool(self.stack and self.stack[-1][1])
                  or tag in ('script', 'style', 'template', 'noscript', 'iframe', 'textarea')
                  or 'hidden' in a or a.get('aria-hidden', '').strip().lower() == 'true'
                  or self.visibility.hidden_style(a.get('style', '')))
        if not hidden and tag == 'input' and a.get('type', '').lower() == 'password':
            self.password_input = True
        if tag not in self.visibility.VOID:
            self.stack.append((tag, hidden))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if not self.stack or not self.stack[-1][1]:
            self.parts.append(data)

    def blocked(self):
        return self.password_input or any(WALL.search(' '.join(sep.join(self.parts).split()))
                                          for sep in (' ', ''))


def public_addresses(host, resolver=socket.getaddrinfo):
    result = []
    for info in resolver(host, 443, type=socket.SOCK_STREAM):
        raw = info[4][0]
        address = ipaddress.ip_address(raw)
        effective = address.ipv4_mapped if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped else address
        if (not effective.is_global or effective.is_multicast or effective.is_reserved or
                any(address in net for net in TRANSITION_NETWORKS)):
            raise Rejected('non_public_destination')
        result.append(raw)
    if not result:
        raise Rejected('dns_empty')
    return sorted(set(result))


class PinnedTLS(http.client.HTTPSConnection):
    def __init__(self, host, ip, timeout):
        super().__init__(host, port=443, timeout=timeout, context=ssl.create_default_context())
        self.ip = ip
        self.transport = None

    def connect(self):
        raw = socket.create_connection((self.ip, 443), self.timeout)
        self.transport = raw
        try:
            if raw.getpeername()[0] != self.ip:
                raise Rejected('peer_mismatch')
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
            self.transport = self.sock
        except BaseException:
            raw.close()
            raise


class NetworkGate:
    def __init__(self, worker, reservation):
        self.worker, self.reservation = worker, reservation
        self.connections = set()
        self.lock = threading.Lock()
        self.cancelled = False
        self.stopped = False
        worker.supervisor.gates[reservation['id']] = self

    def cancel(self):
        with self.lock:
            self.cancelled = True
            for conn in tuple(self.connections):
                transport = conn.transport or conn.sock
                if transport:
                    try: transport.shutdown(socket.SHUT_RDWR)
                    except OSError: pass
                    transport.close()
                conn.close()

    def _retry_after(self, value, now, fallback):
        try: return now + max(0, int(value))
        except (TypeError, ValueError, OverflowError):
            try: return max(now, email.utils.parsedate_to_datetime(value).timestamp())
            except (TypeError, ValueError, OverflowError): return now + fallback

    def stop(self, host, status=None, retry_after=None):
        """Latch the whole job and persist a hold only on the responding host."""
        self.stopped = True
        w = self.worker
        now = w.clock()
        reason = 'blocked_page' if status is None else 'server_stop'
        server_error = status is not None and 500 <= status < 600
        until = now + (300 if server_error else 86400)
        if status in (429, 503):
            until = self._retry_after(retry_after, now, 3600 if status == 429 else 300)
        with w.store.transaction() as db:
            if server_error and db.execute('SELECT failures FROM domains WHERE host=?', (host,)).fetchone()[0] >= 2:
                until = 1e20  # operator intervention
            db.execute('UPDATE domains SET stopped_until=max(stopped_until,?), failures=failures+? WHERE host=?',
                       (until, int(server_error), host))
            db.execute('INSERT INTO audit(operation,reason,at) VALUES (?,?,?)', ('network_stop', reason, now))
        raise Rejected(reason)

    def request(self, url, method='GET', resource_type='document', browser=False):
        if self.stopped:
            raise Rejected('domain_held')
        if self.cancelled or method not in ('GET', 'HEAD') or resource_type not in ('document', 'script', 'stylesheet', 'fetch', 'xhr'):
            raise Rejected('request_not_allowed')
        w = self.worker
        auxiliary = browser and resource_type != 'document'
        url = collection_url(url, rendering=auxiliary)
        policy = policy_for(w.cfg, url, browser, now=w.clock(), rendering=auxiliary)
        delay = 0
        if is_korean_news(url):
            delay = max(5, w.cfg['min_interval'], float(policy.get('crawl_delay', 0)))
            try:
                delay = max(delay, self._robots(url, browser, delay))
            except Rejected as exc:
                w.store.db.execute('INSERT INTO audit(operation,reason,at) VALUES (?,?,?)',
                                   ('news_robots', str(exc), w.clock()))
                raise
        return self._dispatch(url, method, browser, delay, document=resource_type == 'document')

    def _robots(self, url, browser, delay):
        w = self.worker
        host = urlsplit(url).hostname
        origin = 'https://' + urlsplit(url).netloc
        target = origin + '/robots.txt'
        with host_lock(w.store.path.parent, host, robots=True):
            current(w.store.db, self.reservation, w.clock(), running=True)
            cached = w.store.db.execute('SELECT body FROM news_robots WHERE origin=? AND expires_at>?',
                                        (origin, w.clock())).fetchone()
            if cached:
                parser = KoreanNewsRobots(cached['body'], user_agent=USER_AGENT)
            else:
                visited = set()
                for _ in range(w.cfg['max_redirects'] + 1):
                    visited.add(target)
                    result = self._dispatch(target, 'GET', browser, delay, robots_for=url)
                    if result['status'] not in REDIRECT_STATUSES:
                        break
                    target = result['headers']['location']
                    parts = urlsplit(target)
                    if (target in visited or f'{parts.scheme}://{parts.netloc}' != origin
                            or parts.path != '/robots.txt'):
                        raise Rejected('robots_unavailable')
                if result['status'] not in (200, 404, 410):
                    raise Rejected('robots_unavailable')
                decoded = result['body'].decode('utf-8', 'replace')
                if re.match(r'^\s*(?:access denied|just a moment|captcha|verify you are human|login required)', decoded, re.I):
                    self.stop(host)
                body = ''
                if result['status'] == 200:
                    if decoded.lstrip().startswith('<'):
                        raise Rejected('robots_unavailable')
                    body = '\n'.join(line.split('#', 1)[0].strip() for line in decoded.splitlines()
                                     if ROBOTS_DIRECTIVE.match(line))
                    try:
                        safe = text(unquote(body)) == unquote(body)
                    except Rejected:
                        safe = False
                    if not safe:
                        body = 'User-agent: *\nDisallow: /'
                parser = KoreanNewsRobots(body, user_agent=USER_AGENT)
                now = w.clock()
                with w.store.transaction() as db:
                    db.execute('INSERT OR REPLACE INTO news_robots VALUES (?,?,?,?,?)',
                               (origin, body, parser.delay, now, now + ROBOTS_TTL))
                    # Apply a newly learned crawl delay to the robots dispatch too.
                    if parser.delay > delay:
                        db.execute('UPDATE domains SET next_at=next_at+? WHERE host=?',
                                   (parser.delay - delay, host))
            if not parser.can_fetch(url):
                raise Rejected('robots_disallowed')
            return parser.delay

    def _dispatch(self, url, method, browser, delay, *, robots_for=None, document=False):
        w, res = self.worker, self.reservation
        # Only _robots can use the path exemption, for the authorized origin.
        collection_url(url, rendering=browser and not document)
        if robots_for:
            target, origin = urlsplit(url), urlsplit(robots_for)
            if (target.netloc != origin.netloc or target.path != '/robots.txt'):
                raise Rejected('robots_unavailable')
        authorization_url = robots_for or url
        policy_for(w.cfg, authorization_url, browser, now=w.clock(), rendering=browser and not document)
        extension_origin = res.get('extension_origin')
        origin = 'https://' + urlsplit(res['url']).netloc
        if extension_origin and not w.browser_grant_enabled(w.store.db, origin, extension_origin):
            raise Rejected('permission_revoked')
        host = urlsplit(url).hostname
        domain = w.store.db.execute('SELECT next_at,stopped_until FROM domains WHERE host=?', (host,)).fetchone()
        if self.stopped or (domain and domain['stopped_until'] > w.clock()):
            raise Rejected('domain_held')
        # Waiting never holds a SQLite transaction. Recheck authority afterwards.
        if delay and domain and domain['next_at'] > w.clock():
            wait = domain['next_at'] - w.clock()
            if w.clock() + wait >= res['expires']:
                raise Rejected('lease_too_short')
            time.sleep(wait)
        if extension_origin:
            from .consent import require
            require(w, res, 'https://' + urlsplit(url).netloc)
        ips = public_addresses(host)
        request_id, conn, response = str(uuid.uuid4()), None, None
        with w.store.transaction() as db:
            row = current(db, res, w.clock(), running=True)
            if extension_origin and not w.browser_grant_enabled(db, origin, extension_origin):
                raise Rejected('permission_revoked')
            policy_for(w.cfg, authorization_url, browser, now=w.clock(), rendering=browser and not document)
            if row['request_count'] >= w.cfg['max_requests']:
                raise Rejected('request_budget_exhausted')
            db.execute('INSERT OR IGNORE INTO domains(host) VALUES (?)', (host,))
            domain = db.execute('SELECT * FROM domains WHERE host=?', (host,)).fetchone()
            if (self.stopped or domain['stopped_until'] > w.clock()
                    or (delay and domain['next_at'] > w.clock()) or domain['owner'] not in (None, res['id'])):
                raise Rejected('domain_held')
            if db.execute("SELECT 1 FROM requests WHERE host=? AND state='active'", (host,)).fetchone():
                raise Rejected('domain_busy')
            # Subresources/redirects also occupy their domain until the entire
            # generation is drained. Finishing one socket cannot free a lease.
            if domain['owner'] is None:
                db.execute('UPDATE domains SET owner=?,epoch=epoch+1 WHERE host=?', (res['id'], host))
            db.execute('INSERT INTO requests VALUES (?,?,?,?,?,?)', (request_id, res['id'], res['generation'], host, 'active', w.clock()))
            db.execute('UPDATE domains SET next_at=? WHERE host=?', (w.clock() + delay, host))
            db.execute('UPDATE reservations SET request_count=request_count+1 WHERE id=?', (res['id'],))
        try:
            conn = PinnedTLS(host, ips[0], min(w.cfg['request_timeout'], max(0.1, res['expires'] - w.clock())))
            with self.lock:
                if self.cancelled:
                    raise Rejected('lease_revoked')
                self.connections.add(conn)
            current(w.store.db, res, w.clock(), running=True)
            u = urlsplit(url)
            conn.request(method, u.path + ('?' + u.query if u.query else ''), headers={
                'User-Agent': USER_AGENT, 'Accept-Encoding': 'identity', 'Accept': '*/*'})
            response = conn.getresponse()
            status = response.status
            if status in REFUSAL_STATUSES or 500 <= status < 600:
                self.stop(host, status, response.getheader('Retry-After'))
            content_type = response.getheader('Content-Type', '')
            ctype = content_type.split(';')[0].strip().lower()
            headers = {}
            encoded = response.getheader('Content-Encoding', 'identity') != 'identity'
            # Inspect readable error pages for explicit walls, even on a 404.
            if (document and status != 200 and status not in REDIRECT_STATUSES
                    and (encoded or ctype not in ALLOWED_TYPES)):
                raise Rejected('http_status')
            if encoded:
                raise Rejected('compressed_response_not_allowed')
            if status in REDIRECT_STATUSES:
                try:
                    location = response.getheader('Location', '').strip()
                    if not location:
                        raise Rejected('invalid_redirect')
                    headers['location'] = collection_url(urljoin(url, location), rendering=browser and not document)
                except Rejected:
                    if robots_for:
                        raise Rejected('robots_unavailable') from None
                    raise
                except ValueError:
                    raise Rejected('robots_unavailable' if robots_for else 'invalid_redirect') from None
                if not robots_for:
                    policy_for(w.cfg, headers['location'], browser, now=w.clock(), rendering=browser and not document)
                    # No destination socket has been opened yet.
                    public_addresses(urlsplit(headers['location']).hostname)
                body = b''
            elif robots_for and status in (404, 410) and not ctype:
                body = b''
            else:
                if ctype not in ALLOWED_TYPES:
                    raise Rejected('media_not_allowed')
                # Bound the total response deadline, including slow trickles.
                chunks, size = [], 0
                deadline = min(res['expires'], w.clock() + w.cfg['request_timeout'])
                while not response.isclosed():
                    current(w.store.db, res, w.clock(), running=True)
                    remaining = deadline - w.clock()
                    if remaining <= 0:
                        raise Rejected('response_deadline')
                    if conn.transport:
                        conn.transport.settimeout(remaining)
                    chunk = response.read1(min(65536, w.cfg['max_response_bytes'] + 1 - size))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    size += len(chunk)
                    if size > w.cfg['max_response_bytes']:
                        raise Rejected('response_too_large')
                body = b''.join(chunks)
                if len(body) > w.cfg['max_response_bytes']:
                    raise Rejected('response_too_large')
                if ctype in HTML_TYPES:
                    screen = BlockScreen()
                    screen.feed(body.decode('utf-8', 'replace'))
                    screen.close()
                    if screen.blocked():
                        self.stop(host)
                elif ctype == 'text/plain':
                    sample = body[:16384].decode('utf-8', 'replace')
                    directives = robots_for and any(ROBOTS_DIRECTIVE.match(line) for line in sample.splitlines())
                    if not directives and WALL.search(' '.join(sample.split())):
                        self.stop(host)
                headers['content-type'] = content_type  # Preserve charset for rendered Korean text/URLs.
            with w.store.transaction() as db:
                row = current(db, res, w.clock(), running=True)
                if row['byte_count'] + len(body) > w.cfg['max_total_bytes']:
                    raise Rejected('total_bytes_exhausted')
                db.execute('UPDATE reservations SET byte_count=byte_count+? WHERE id=?', (len(body), res['id']))
                if 200 <= status < 400:
                    db.execute('UPDATE domains SET failures=0 WHERE host=?', (host,))
            return {'url': url, 'status': status, 'headers': headers, 'body': body}
        except ssl.SSLCertVerificationError:
            raise Rejected('tls_certificate_failure') from None
        except OSError as exc:
            raise Rejected('network_failure_' + str(exc.errno)) from None
        except http.client.HTTPException:
            raise Rejected('http_protocol_failure') from None
        except UnicodeError:
            raise Rejected('url_encoding_failure') from None
        finally:
            if conn:
                if response:
                    response.close()
                if conn.transport:
                    conn.transport.close()
                conn.close()
                with self.lock:
                    self.connections.discard(conn)
            w.store.db.execute("UPDATE requests SET state='closed' WHERE id=?", (request_id,))

    def fetch(self, url):
        history = []
        for _ in range(self.worker.cfg['max_redirects'] + 1):
            response = self.request(url)
            if response['status'] in REDIRECT_STATUSES:
                history.append({'url': url, 'status': response['status']})
                url = response['headers']['location']
                continue
            if response['status'] != 200:
                raise Rejected('http_status')
            response['redirects'] = history
            return response
        raise Rejected('redirect_limit')
