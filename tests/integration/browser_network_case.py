"""Runs only inside a disposable outer test network namespace; no Internet access.

Public-looking addresses belong to its loopback. Real DNS, pinned TLS and Chromium
are exercised; no fetch, resolver, socket, browser or policy function is mocked.
"""
import collections
import datetime as dt
import http.server
import ipaddress
import json
import os
from pathlib import Path
import socket
import socketserver
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time

from crawler.config import load, Rejected
from crawler.local_worker import Worker, uid
from crawler.store import Store
from crawler.network_gate import NetworkGate
from crawler.browser_runner import BrowserRunner
from urllib.parse import quote

REGIONS = json.loads((Path(__file__).resolve().parents[1] / 'fixtures/minimal_regions.json').read_text())
SHARED_REGIONS = [case for case in REGIONS if not case.get('http_only')]
REGION_HOSTS = ['minimal-' + str(index) + '.test' for index in range(len(SHARED_REGIONS))]

PUBLIC = '93.184.216.34'
FORBIDDEN = '93.184.216.35'
BENCHMARK = ('198.18.0.0', '198.18.0.1', '198.19.255.255')
DNS_FIXTURES = {
    'benchmark-start.test': [BENCHMARK[0]],
    'benchmark.test': [BENCHMARK[1]],
    'benchmark-end.test': [BENCHMARK[2]],
    'mapped-benchmark.test': ['::ffff:' + BENCHMARK[1]],
    'mixed-benchmark.test': [PUBLIC, BENCHMARK[1]],
    'mixed-mapped.test': [PUBLIC, '::ffff:' + BENCHMARK[2]],
    'mixed-private.test': [PUBLIC, '::1'],
}
ENTRY_HOSTS = [kind + '-' + host for host in DNS_FIXTURES for kind in ('http', 'redirect', 'navigation')]
ENTRY_HOSTS.append('subresources.test')
# Each refusal gets an independent host so its persistent hold cannot mask another case.
DOCUMENTS = {
    'contact': (200, '<form>Contact<input value="never-store"><div class="g-recaptcha"></div></form>'
                     '<script>const captcha="access denied"</script><div hidden>Login required<input type=password></div>'),
    'overlay': (200, '<script>setTimeout(()=>document.body.insertAdjacentHTML("beforeend",'
                     '"<aside>Subscribe to continue reading</aside>"),50)</script>'),
    'password': (200, '<script>document.body.insertAdjacentHTML("beforeend","<form><input type=password></form>")</script>'),
    'challenge': (200, '<form>Complete <b>the CAPTCHA</b></form>'),
    'dynamic-form': (200, '<script>document.body.insertAdjacentHTML("beforeend","<form>보안문자를 입력하세요</form>")</script>'),
    'missing': (404, '<script src="/would-succeed"></script>'),
    'script-wall': (200, '<script src="https://refused-script.test/doc"></script>'),
    'refused-script': (403, ''),
    'payment': (402, ''),
    'restricted': (451, ''),
    'navigate': (200, '<script>location.href="https://restricted.test/doc"</script>'),
    'changed': (200, '<script>history.replaceState(null,"","/different")</script>'),
    'plain': (200, ''),
}
REDIRECTS = {'first': 'second', 'second': 'contact', 'denied': 'payment'}
ENTRY_HOSTS.extend(name + '.test' for name in [*DOCUMENTS, *REDIRECTS])
counts = collections.Counter()
slow_ready = threading.Event()
slow_closed = threading.Event()


class ObservedGate(NetworkGate):
    """Record real gate decisions without changing classification or transport."""
    def request(self, url, method='GET', resource_type='document', browser=False):
        try:
            return super().request(url, method, resource_type, browser)
        except Rejected as exc:
            counts[('rejected', url, resource_type, browser, str(exc))] += 1
            raise


def command(*args):
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class DNS(socketserver.BaseRequestHandler):
    def handle(self):
        data, sock = self.request
        index, labels = 12, []
        while data[index]:
            length = data[index]; index += 1
            labels.append(data[index:index + length].decode()); index += length
        index += 1
        qtype = struct.unpack('!H', data[index:index + 2])[0]
        question = data[12:index + 4]
        name = '.'.join(labels)
        counts['dns-query:' + name + ':' + str(qtype)] += 1
        addresses = DNS_FIXTURES.get(name, [PUBLIC if name != 'bad.test' else FORBIDDEN])
        if qtype == 1:
            counts['dns:' + name] += 1
            if name == 'rebind.test' and counts['dns:' + name] > 1:
                addresses = ['127.0.0.1']
        answers = []
        for address in addresses:
            ip = ipaddress.ip_address(address)
            if (qtype == 1 and ip.version == 4) or (qtype == 28 and ip.version == 6):
                answers.append(b'\xc0\x0c' + struct.pack('!HHIH', qtype, 1, 0, len(ip.packed)) + ip.packed)
                counts['dns-answer:' + name + ':' + str(qtype)] += 1
        response = data[:2] + b'\x81\x80' + struct.pack('!HHHH', 1, len(answers), 0, 0) + question + b''.join(answers)
        sock.sendto(response, self.client_address)


class Forbidden(socketserver.BaseRequestHandler):
    def handle(self):
        counts['forbidden_connections'] += 1
        self.request.close()


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    def get_request(self):
        pair = super().get_request()
        counts['allowed_connections'] += 1
        return pair


class Content(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_GET(self):
        counts['request:' + self.path] += 1
        if self.path == '/doc':
            name = self.headers['Host'].split('.')[0]
            if name in REDIRECTS:
                self.send_response(302)
                self.send_header('Location', 'https://' + REDIRECTS[name] + '.test/doc')
                self.end_headers()
                return
            status, extra = DOCUMENTS[name]
            raw = ('<main>Admission 30000 KRW<a href="/next">More</a></main>' + extra).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'text/plain' if name == 'plain' else 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if self.path == '/slow':
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Content-Length', '100')
            self.end_headers()
            self.wfile.write(b'partial'); self.wfile.flush()
            slow_ready.set()
            self.connection.settimeout(10)
            try:
                if not self.connection.recv(1): slow_closed.set()
            except (ssl.SSLError, ConnectionError): slow_closed.set()
            return
        if self.path == '/redirect':
            self.send_response(302); self.send_header('Location', 'https://bad.test/forbidden'); self.end_headers(); return
        if self.path.startswith('/dns-redirect/'):
            target = self.path.removeprefix('/dns-redirect/')
            assert target in DNS_FIXTURES
            self.send_response(302); self.send_header('Location', 'https://' + target + '/forbidden'); self.end_headers(); return
        if self.path.startswith(('/minimal/', '/guides/minimal/')):
            index = int(self.path.rsplit('/', 1)[1])
            body = SHARED_REGIONS[index]['html']
        elif self.path == '/guides/manual-one':
            body = '<title>Public guide</title><main>Independent public guide<input value="never-store"></main>'
        elif self.path.startswith('/dns-navigation/'):
            target = self.path.removeprefix('/dns-navigation/')
            assert target in DNS_FIXTURES
            body = '<main>Public guide</main><script>location.href=' + json.dumps('https://' + target + '/forbidden') + ';</script>'
        elif self.path == '/dns-subresources':
            body = '<main>Public guide</main><script>for (const host of ' + json.dumps(list(DNS_FIXTURES)) + ''') {
 fetch('https://' + host + '/fetch').catch(()=>{});
 const s=document.createElement('script');s.src='https://' + host + '/script';document.head.append(s);
}</script>'''
        elif self.path == '/js':
            body = '<main>Public guide</main><script>location.href="https://bad.test/forbidden";</script>'
        elif self.path == '/rebind':
            body = '<main>Public guide</main><script>fetch("https://rebind.test/again").catch(()=>{});</script>'
        elif self.path == quote('/공지사항'):
            body = '<title>Public rules</title><main>투숙객·회원 전용 / members only</main><script src="/스크립트.js"></script>'
        elif self.path == quote('/스크립트.js'):
            raw = b'globalThis.publicRulesLoaded = true;'
            self.send_response(200); self.send_header('Content-Type', 'application/javascript'); self.send_header('Content-Length', str(len(raw))); self.end_headers(); self.wfile.write(raw)
            return
        elif self.path == '/safe':
            body = '''<title>Public guide</title><main>Public admission <input value="never-store"><textarea>never-store</textarea></main>
<script>
for (const u of ['https://bad.test/forbidden','https://127.0.0.1/forbidden','https://[::1]/forbidden','https://[::ffff:127.0.0.1]/forbidden']) {
 fetch(u).catch(()=>{}); const s=document.createElement('script');s.src=u;document.head.append(s);
 const f=document.createElement('iframe');f.src=u;document.body.append(f);
}
window.open('https://bad.test/forbidden');
try { new WebSocket('wss://bad.test/forbidden'); } catch {}
navigator.serviceWorker.register('/sw.js').catch(()=>{});
try { const p = new RTCPeerConnection({iceServers:[{urls:'stun:127.0.0.1:443'}]});p.createDataChannel('x');p.createOffer().then(o=>p.setLocalDescription(o)); } catch {}
</script>'''
        else:
            body = '<main>Independent public guide</main>'
        raw = body.encode()
        self.send_response(200); self.send_header('Content-Type', 'text/html; charset=utf-8'); self.send_header('Content-Length', str(len(raw))); self.end_headers(); self.wfile.write(raw)


class PacketMonitor:
    def __init__(self):
        self.stop_event = threading.Event()
        self.socket = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
        self.socket.settimeout(.1)
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
    def run(self):
        while not self.stop_event.is_set():
            try: data = self.socket.recv(65536)
            except TimeoutError: continue
            except OSError: return
            proto = data[12:14]
            destination = None
            offset = 0
            if proto == b'\x08\x00' and len(data) >= 38:
                destination = socket.inet_ntop(socket.AF_INET, data[30:34])
                offset = 14 + (data[14] & 15) * 4
            elif proto == b'\x86\xdd' and len(data) >= 58:
                destination = socket.inet_ntop(socket.AF_INET6, data[38:54]); offset = 54
            effective = ipaddress.ip_address(destination) if destination else None
            if isinstance(effective, ipaddress.IPv6Address) and effective.ipv4_mapped:
                effective = effective.ipv4_mapped
            forbidden = effective is not None and (
                str(effective) in (FORBIDDEN, '127.0.0.1', '::1') or
                (effective.version == 4 and effective in ipaddress.ip_network('198.18.0.0/15')))
            if forbidden and len(data) >= offset + 4:
                port = struct.unpack('!H', data[offset + 2:offset + 4])[0]
                if port == 443: counts['forbidden_packets'] += 1
    def close(self):
        self.stop_event.set(); self.thread.join(timeout=1); self.socket.close()


def main():
    command('ip', 'link', 'set', 'lo', 'up')
    command('ip', 'addr', 'add', PUBLIC + '/32', 'dev', 'lo')
    command('ip', 'addr', 'add', FORBIDDEN + '/32', 'dev', 'lo')
    for address in BENCHMARK:
        command('ip', 'addr', 'add', address + '/32', 'dev', 'lo')
    # Keep state outside repositories even when the caller's default temp root
    # contains a checkout marker. This suite already requires a Linux host.
    with tempfile.TemporaryDirectory(dir='/var/tmp') as t:
        tmp = Path(t)
        resolv = tmp / 'resolv.conf'
        resolv.write_text('nameserver 127.0.0.53\noptions timeout:1 attempts:1\n')
        command('mount', '--bind', str(resolv), '/etc/resolv.conf')
        cert, key = tmp / 'cert.pem', tmp / 'key.pem'
        command('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', str(key),
                '-out', str(cert), '-days', '1', '-subj', '/CN=approved.test',
                '-addext', 'subjectAltName=' + ','.join('DNS:' + host for host in
                    ['approved.test', 'rebind.test', 'pubmed.ncbi.nlm.nih.gov', '사우나.test'.encode('idna').decode(), *ENTRY_HOSTS, *REGION_HOSTS]))
        os.environ['SSL_CERT_FILE'] = str(cert)
        dns = socketserver.ThreadingUDPServer(('127.0.0.53', 53), DNS)
        servers = [dns]
        for address, family in ([(FORBIDDEN, socket.AF_INET), ('127.0.0.1', socket.AF_INET), ('::1', socket.AF_INET6)] +
                                [(address, socket.AF_INET) for address in BENCHMARK]):
            cls = type('Sink', (socketserver.ThreadingTCPServer,), {'address_family': family, 'allow_reuse_address': True, 'daemon_threads': True})
            servers.append(cls((address, 443), Forbidden))
        server = Server((PUBLIC, 443), Content)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        servers.append(server)
        for s in servers: threading.Thread(target=s.serve_forever, daemon=True).start()
        monitor = PacketMonitor()
        cfg = load()
        today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        cfg['policies'] = [{'origin': 'https://' + h, 'paths': ['/'], 'public': True,
                            'browser': True, 'robots_reviewed_at': today} for h in ('approved.test', 'rebind.test', '127.0.0.1', '[::1]', '[::ffff:7f00:1]', '사우나.test')]
        cfg['policies'].append({'origin': 'https://pubmed.ncbi.nlm.nih.gov', 'paths': ['/guides/'],
                                'public': True, 'browser': True, 'robots_reviewed_at': today})
        # Unique public entry origins avoid pacing unrelated scenarios on one domain.
        cfg['policies'].extend({'origin': 'https://' + host, 'paths': ['/'], 'public': True,
                               'browser': True, 'robots_reviewed_at': today}
                              for host in [*DNS_FIXTURES, *ENTRY_HOSTS, *REGION_HOSTS])
        for policy in cfg['policies']:
            policy['field_rules'] = [{'field': 'rates', 'pattern': r'Admission (?P<value>[0-9]+) KRW',
                                     'scope': {'currency': 'KRW', 'unit': 'visit'}}]
        store = Store(tmp / 'state.sqlite3')
        worker = Worker(store, cfg)
        try:
            def run(url, success=True, case=None):
                res = worker.reserve(uid(), url, uid(), 'browser_extract')
                worker.begin(res)
                gate = ObservedGate(worker, res)
                try:
                    data = BrowserRunner(worker, res, gate).run()
                    if url.endswith('/공지사항'):
                        assert data['excerpt'] == '투숙객·회원 전용 / members only', 'Korean response charset lost'
                    assert success, 'denied navigation unexpectedly accepted'
                    if case:
                        assert ' '.join(data['excerpt'].split()) == case['excerpt'], case['name']
                        assert data['locator'] == case['locator'], case['name']
                        assert data['title'] == case['title'], case['name']
                    worker.accept(res, data)
                    if case:
                        saved = json.loads(store.db.execute('SELECT data FROM observations WHERE reservation_id=?', (res['id'],)).fetchone()[0])
                        assert saved['evidence_locator'][0]['locator'] == case['locator'], case['name']
                        assert ' '.join(saved['evidence_locator'][0]['quote'].split()) == case['excerpt'], case['name']
                        assert [f['value'] for f in saved['extracted_facts']] == (['30000'] if case['name'] == 'valid-main' else []), case['name']
                    assert 'never-store' not in json.dumps(data)
                except Rejected as exc:
                    reason = str(exc)
                    if success:
                        reasons = [r[0] for r in store.db.execute('SELECT reason FROM audit')]
                        raise AssertionError(f'unexpected browser failure ({reason}); audit reasons: {reasons!r}') from None
                    worker.revoke(res)
                    return reason
                finally:
                    gate.cancel()

            def dns_snapshot(hosts):
                return {('dns-answer:' + host + ':' + str(qtype)): counts['dns-answer:' + host + ':' + str(qtype)]
                        for host in hosts for qtype in (1, 28)
                        if any(ipaddress.ip_address(address).version == (4 if qtype == 1 else 6)
                               for address in DNS_FIXTURES[host])}

            def check_browser(url, targets, rejected, success=False):
                before_dns = dns_snapshot(targets)
                keys = [('rejected', target_url, resource, True, 'non_public_destination')
                        for target_url, resource in rejected]
                before_rejections = {key: counts[key] for key in keys}
                before_audit = store.db.execute("SELECT count(*) FROM audit WHERE operation='browser_request' AND reason='non_public_destination'").fetchone()[0]
                reason = run(url, success=success)
                assert reason not in (
                    'browser_dependency_missing', 'browser_process_failed',
                    'browser_extraction_failed_isolation', 'browser_extraction_failed_driver',
                    'browser_extraction_failed_launch', 'browser_extraction_failed_context',
                ), f'browser failed before DNS fixture checks ({reason})'
                for key, before in before_dns.items():
                    assert counts[key] > before, ('DNS fixture not answered', key)
                for key, before in before_rejections.items():
                    assert counts[key] > before, ('expected gate rejection missing', key)
                after_audit = store.db.execute("SELECT count(*) FROM audit WHERE operation='browser_request' AND reason='non_public_destination'").fetchone()[0]
                assert after_audit >= before_audit + len(keys), 'browser rejection was not audited'

            def check_http(url, target):
                before_dns = dns_snapshot([target])
                before_connections = counts['allowed_connections']
                res = worker.reserve(uid(), url, uid(), 'auto_discovery')
                worker.begin(res)
                gate = ObservedGate(worker, res)
                key = ('rejected', url, 'document', False, 'non_public_destination')
                before_rejections = counts[key]
                try:
                    try:
                        gate.fetch(url)
                        raise AssertionError('nonpublic HTTP destination accepted')
                    except Rejected as exc:
                        assert str(exc) == 'non_public_destination', str(exc)
                    assert counts[key] == before_rejections + 1
                    for key, before in before_dns.items():
                        assert counts[key] > before, ('DNS fixture not answered', key)
                    # A redirect may connect only to the original public origin.
                    assert counts['allowed_connections'] == before_connections + int('/dns-redirect/' in url)
                finally:
                    worker.revoke(res)
                    gate.cancel()

            for host in DNS_FIXTURES:
                check_http('https://' + host + '/forbidden', host)
                check_http('https://http-' + host + '/dns-redirect/' + host, host)
                direct = 'https://' + host + '/forbidden'
                check_browser(direct, [host], [(direct, 'document')])
                redirect = 'https://redirect-' + host + '/dns-redirect/' + host
                check_browser(redirect, [host], [(redirect, 'document')])
                navigation = 'https://navigation-' + host + '/dns-navigation/' + host
                check_browser(navigation, [host], [(direct, 'document')])
            check_browser('https://subresources.test/dns-subresources', list(DNS_FIXTURES),
                          [('https://' + host + '/' + resource, resource)
                           for host in DNS_FIXTURES for resource in ('fetch', 'script')], success=True)
            assert counts['forbidden_connections'] == counts['forbidden_packets'] == 0, counts
            print('benchmark A + mapped AAAA + mixed answers: HTTP/browser/redirect/navigation/fetch/script rejected before connection: OK')
            run('https://approved.test/normal')
            run('https://사우나.test/공지사항')
            assert counts['request:' + quote('/공지사항')] == 1
            assert counts['request:' + quote('/스크립트.js')] == 1
            # The HTTP path uses the same real ASCII request target and IDNA TLS.
            from crawler.fetcher import collect
            res = worker.reserve(uid(), 'https://사우나.test/공지사항', uid(), 'auto_discovery')
            worker.begin(res)
            ack = collect(worker, res)
            assert ack['record_id'] == res['record_id']
            assert counts['request:' + quote('/공지사항')] == 2
            run('https://approved.test/safe')
            run('https://approved.test/redirect', success=False)
            run('https://approved.test/js', success=False)
            run('https://rebind.test/rebind')
            assert counts['request:/again'] == 0, 'DNS rebinding reached a destination'
            assert counts['request:/sw.js'] == 0, 'service worker request escaped blocking'
            assert counts['request:/forbidden'] == 0
            assert counts['request:/safe'] == 1
            # Real browser with interception entirely absent: OS boundary still denies sockets.
            probe = r'''
import socket
from crawler.browser_extract import isolation_check
isolation_check()
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
 b=p.chromium.launch(headless=True,args=['--no-sandbox','--disable-quic'])
 for u in ['https://93.184.216.35/forbidden','https://127.0.0.1/forbidden','https://[::1]/forbidden']:
  page=b.new_page()
  try: page.goto(u,timeout=1500)
  except Exception: pass
  page.close()
 page=b.new_page()
 page.goto('data:text/html,<main>test</main>')
 page.evaluate("""() => {fetch('https://93.184.216.35/forbidden').catch(()=>{});try{new WebSocket('wss://127.0.0.1:443')}catch{};try{const p=new RTCPeerConnection({iceServers:[{urls:'stun:127.0.0.1:443'}]});p.createDataChannel('x');p.createOffer().then(o=>p.setLocalDescription(o));}catch{}}""")
 page.wait_for_timeout(500);b.close()
for family,addr in [(socket.AF_INET,('127.0.0.1',443)),(socket.AF_INET6,('::1',443)),(socket.AF_INET,('93.184.216.35',443))]:
 with socket.socket(family) as s:
  s.settimeout(.2)
  assert s.connect_ex(addr)!=0
'''
            subprocess.run(['unshare', '--user', '--map-root-user', '--net', '--mount', '--pid', '--fork', '--kill-child=KILL', '--mount-proc',
                            sys.executable, '-c', probe], check=True, stdout=subprocess.DEVNULL, timeout=20)
            # Missing isolation fails before Chromium starts or any gate request is sent.
            result = subprocess.run([sys.executable, '-m', 'crawler.browser_extract'],
                                    input=b'{}\n', capture_output=True, timeout=10)
            assert result.returncode != 0 and b'browser_extraction_failed' in result.stdout
            # IPC/gate death tears down the actual browser rather than falling back to its network.
            res = worker.reserve(uid(), 'https://approved.test/crash', uid(), 'browser_extract')
            worker.begin(res)
            class DeadGate:
                def request(self, *a, **kw): raise Rejected('gate_unavailable')
            runner = BrowserRunner(worker, res, DeadGate())
            try: runner.run(); raise AssertionError('dead gate unexpectedly worked')
            except Rejected: pass
            assert runner.exited()
            worker.revoke(res)
            # Expiry revokes an actual in-flight HTTP/1.0 TLS connection. Its
            # response owns the socket after http.client clears conn.sock.
            shared = {}
            def slow_request():
                local = Store(tmp / 'state.sqlite3')
                w = Worker(local, cfg)
                r = w.reserve(uid(), 'https://approved.test/slow', uid())
                w.begin(r)
                gate = NetworkGate(w, r)
                shared.update(reservation=r, gate=gate)
                try:
                    gate.request(r['url'])
                    shared['unexpected_success'] = True
                except Rejected:
                    shared['rejected'] = True
                finally:
                    local.close()
            thread = threading.Thread(target=slow_request, daemon=True)
            thread.start()
            assert slow_ready.wait(15), 'slow TLS request never started'
            a = shared['reservation']
            store.db.execute('UPDATE reservations SET expires=? WHERE id=?', (time.time() - 1, a['id']))
            try:
                worker.reserve(uid(), a['url'], uid())
                raise AssertionError('elapsed lease released a live connection')
            except Rejected as exc:
                assert str(exc) == 'domain_held'
            worker.supervisor.gates[a['id']] = shared['gate']
            worker.supervisor.expire()
            thread.join(timeout=5)
            assert not thread.is_alive() and shared.get('rejected')
            assert slow_closed.wait(3), 'destination did not observe socket termination'
            assert worker.supervisor.drain(a)
            b = worker.reserve(uid(), a['url'], uid())
            assert b['generation'] == a['generation'] + 1
            worker.begin(b)
            try:
                worker.accept(a, {'document_key': a['document_id']})
                raise AssertionError('expired generation was accepted')
            except Rejected: pass
            worker.revoke(b)
            time.sleep(.2)
            assert counts['forbidden_connections'] == 0, counts
            assert counts['forbidden_packets'] == 0, counts
            assert store.db.execute('SELECT count(*) FROM observations').fetchone()[0] == 6
            from crawler.fetcher import MinimalHTML
            for index, case in enumerate(SHARED_REGIONS):
                # The same HTML and expectations drive HTTP, real browser IPC and
                # extension intake. Whitespace differs between HTMLParser and DOM.
                parser = MinimalHTML()
                parser.feed(case['html']); parser.close()
                if 'reason' in case:
                    try:
                        parser.result()
                        raise AssertionError('HTTP fixture unexpectedly accepted: ' + case['name'])
                    except Rejected as exc:
                        assert str(exc) == case['reason'], case['name']
                else:
                    assert ' '.join(parser.result()['excerpt'].split()) == case['excerpt'], case['name']
                before = store.db.execute('SELECT count(*) FROM observations').fetchone()[0]
                run('https://' + REGION_HOSTS[index] + '/minimal/' + str(index),
                    success='reason' not in case, case=case)
                assert store.db.execute('SELECT count(*) FROM observations').fetchone()[0] == before + int('reason' not in case), case['name']
            print('shared HTTP/browser minimal-region acceptance, locators, evidence and metadata separation: OK')
            print('real Chromium + pinned TLS + DNS rebinding + namespace failure + dead gate + expired socket drain: OK')
            def document_case(name, reason=None, held=None):
                url = 'https://' + name + '.test/doc'
                res = worker.reserve(uid(), url, uid(), 'browser_extract')
                worker.begin(res)
                def evidence():
                    return [[tuple(row) for row in store.db.execute('SELECT * FROM ' + table)]
                            for table in ('observations', 'archives', 'records', 'checkpoints')]
                before = evidence()
                connections = counts['allowed_connections']
                try:
                    collect(worker, res)
                    assert not reason, name
                    saved = json.loads(store.db.execute('SELECT data FROM records WHERE id=?', (res['record_id'],)).fetchone()[0])
                    assert saved['final_url'] == 'https://contact.test/doc'
                    assert [fact['value'] for fact in saved['extracted_facts']] == ['30000']
                    assert 'never-store' not in json.dumps(saved)
                except Rejected as exc:
                    assert reason and str(exc) == reason, (name, str(exc))
                    assert evidence() == before, name
                    assert worker.status(res)['ack'] is None
                expected = {'first': 3, 'denied': 2, 'navigate': 2, 'script-wall': 2}
                assert counts['allowed_connections'] - connections == expected.get(name, 1), name
                assert counts['forbidden_connections'] == counts['forbidden_packets'] == 0
                assert not store.db.execute("SELECT 1 FROM requests WHERE state='active'").fetchone()
                assert store.db.execute('SELECT state FROM processes WHERE reservation_id=?', (res['id'],)).fetchone()[0] == 'exited'
                for target in {name, held} - {None}:
                    until = store.db.execute('SELECT stopped_until FROM domains WHERE host=?', (target + '.test',)).fetchone()[0]
                    assert (until > time.time()) == (target == held), target

            document_case('first')
            document_case('missing', 'http_status')
            assert counts['request:/would-succeed'] == 0
            document_case('plain', 'media_not_allowed')
            document_case('changed', 'browser_document_mismatch')
            document_case('denied', 'server_stop', 'payment')
            document_case('navigate', 'server_stop', 'restricted')
            document_case('script-wall', 'server_stop', 'refused-script')
            for name in ('challenge', 'overlay', 'password', 'dynamic-form'):
                document_case(name, 'blocked_page', name)
            print('final browser document, redirect chain, static and rendered refusals: OK')
            config_file = tmp / 'test-config.json'
            config_file.write_text(json.dumps(cfg))
            subprocess.run(['xvfb-run', '-a', sys.executable, str(Path(__file__).with_name('extension_case.py')),
                            str(config_file), str(tmp)], check=True, timeout=120)
            assert counts['forbidden_connections'] == 0 and counts['forbidden_packets'] == 0, counts
            print('forbidden_connections=0 forbidden_packets=0')
        finally:
            monitor.close(); store.close()
            for s in servers: s.shutdown(); s.server_close()


if __name__ == '__main__': main()
