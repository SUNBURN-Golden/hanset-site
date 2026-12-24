"""Real headed Chromium extension lifecycle tests, invoked in the isolated test LAN.

Xvfb/xdotool drive the browser's actual optional-host permission prompt.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import http.server
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from playwright.sync_api import sync_playwright
from crawler.config import load, REPO
from crawler.intake import handler
from crawler.local_worker import Worker
from crawler.rate_limiter import KST
from crawler.store import Store
from region_cases import BROWSER_CASES, REPLAY, check_clean, check_evidence


def wait_for(probe, message, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := probe():
            return result
        time.sleep(.05)
    raise AssertionError(message)


def run(config_path, temp):
    cfg = load(config_path)
    source_origin = 'https://pubmed.ncbi.nlm.nih.gov'
    guide_base = source_origin + '/guides/'
    grant_key = 'grant:' + source_origin
    state = Path(temp) / 'extension.sqlite3'
    control = {'drop_result': None, 'drop_begin': False, 'stop': False, 'clock_offset': 0}
    results, posts = [], []
    ready = threading.Event()
    # Keep deliberate lease-expiry jumps away from the collector's midnight cutoff.
    clock_start = datetime(2026, 1, 1, 12, tzinfo=KST).timestamp()
    monotonic_start = time.monotonic()

    def clock():
        return clock_start + (time.monotonic() - monotonic_start) + control['clock_offset']

    def server_thread():
        store = Store(state)
        worker = Worker(store, cfg, clock=clock)
        base = handler(worker)
        class FaultIntake(base):
            def disconnect(self):
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()

            def do_POST(self):
                original = self.rfile
                raw = original.read(int(self.headers['Content-Length']))
                body = json.loads(raw)
                posts.append((self.path, body))
                if self.path == '/result':
                    self.result_entry = {'request': body, 'response': None}
                    results.append(self.result_entry)
                    if control['drop_result'] == 'before':
                        control['drop_result'] = None
                        self.disconnect()
                        return
                try:
                    self.rfile = io.BytesIO(raw)
                    super().do_POST()
                finally:
                    self.rfile = original

            def reply(self, status, value):
                if hasattr(self, 'result_entry'):
                    self.result_entry['response'] = (status, value)
                    if control['drop_result'] == 'after' and status == 200:
                        control['drop_result'] = None
                        self.disconnect()
                        return
                if self.path == '/begin' and control['drop_begin'] and status == 200:
                    control['drop_begin'] = False
                    self.disconnect()
                    return
                super().reply(status, value)
        server = http.server.HTTPServer(('127.0.0.1', 8766), FaultIntake)
        server.timeout = .1
        ready.set()
        try:
            while not control['stop']:
                server.handle_request(); worker.supervisor.expire()
        finally: server.server_close(); store.close()

    def stats():
        store = Store(state, readonly=True)
        try:
            return (store.db.execute('SELECT COALESCE(sum(attempts),0) FROM counters').fetchone()[0],
                    store.db.execute('SELECT count(*) FROM observations').fetchone()[0])
        finally: store.close()

    def reservations_for(url):
        store = Store(state, readonly=True)
        try:
            return [dict(row) for row in store.db.execute(
                'SELECT * FROM reservations WHERE url=? ORDER BY generation', (url,))]
        finally: store.close()

    def observed_reservations(record_id):
        store = Store(state, readonly=True)
        try:
            return [row[0] for row in store.db.execute(
                'SELECT reservation_id FROM observations WHERE record_id=?', (record_id,))]
        finally: store.close()

    def read_record(url):
        with closing(Store(state, readonly=True)) as store:
            return json.loads(store.db.execute('SELECT data FROM records WHERE url=?', (url,)).fetchone()[0])

    def run_once():
        # Use an independent collector so the intake can service consent challenges.
        with closing(Store(state)) as store:
            return Worker(store, cfg, clock=clock).once()

    with sync_playwright() as p:
        ext = str(REPO / 'tools/chrome-clipper')
        profile = str(Path(temp) / 'extension-profile')

        def launch_browser(*, bootstrap=False):
            args = ['--no-sandbox', '--no-proxy-server']
            if bootstrap:
                args.append('--load-extension=' + ext)
            return p.chromium.launch_persistent_context(profile, channel='chromium', headless=False,
                        ignore_https_errors=True, ignore_default_args=['--disable-extensions'], args=args)

        context = launch_browser(bootstrap=True)
        worker = context.service_workers[0] if context.service_workers else context.wait_for_event('serviceworker')
        worker_url = worker.url
        extension_origin = worker_url.rsplit('/', 1)[0]
        # A command-line load is session-only. Reload in the manager to persist the unpacked install.
        settings = context.new_page()
        settings.goto('chrome://extensions/')
        settings.evaluate('chrome.developerPrivate.updateProfileConfiguration({inDeveloperMode: true})')
        with context.expect_event('serviceworker', predicate=lambda w: w.url == worker_url) as reloaded:
            settings.evaluate('id => chrome.developerPrivate.reload(id)', extension_origin.split('://')[1])
        worker = reloaded.value
        # A real action invocation grants activeTab on the synthetic unapproved host.
        settings.evaluate("""id => chrome.developerPrivate.updateExtensionCommand({
            extensionId: id, commandName: '_execute_action', keybinding: 'Ctrl+Shift+Y'
        })""", extension_origin.split('://')[1])
        settings.close()
        cfg['extension_origins'] = [extension_origin]
        popup = context.new_page(); popup.goto(extension_origin + '/popup.html')
        popup.select_option('#origin', source_origin)
        # Denying the actual permission dialog must stop before any intake job.
        popup.click('#approve')
        popup.wait_for_timeout(1500)
        subprocess.run(['xdotool', 'key', 'Return'], check=True)
        popup.wait_for_timeout(700)
        assert not popup.evaluate("chrome.permissions.contains({origins:['http://127.0.0.1/*']})")
        assert not popup.evaluate("chrome.storage.local.get('jobs').then(o=>o.jobs)")
        assert '거절' in popup.locator('#status').inner_text()
        popup.click('#approve')
        # Chromium temporarily disables Allow to prevent accidental prompt clicks.
        popup.wait_for_timeout(1500)
        subprocess.run(['xdotool', 'key', 'Tab', 'Return'], check=True)
        popup.wait_for_timeout(700)
        assert worker.evaluate("chrome.permissions.contains({origins:['http://127.0.0.1/*','https://pubmed.ncbi.nlm.nih.gov/*']})")

        def send(action):
            return popup.evaluate('action => chrome.runtime.sendMessage({action})', action)

        def expect_state(action, state):
            assert send(action) == {'ok': True, 'state': state}

        def queue():
            return popup.evaluate("chrome.storage.local.get('jobs').then(o => o.jobs || {})")

        def saved_job(url):
            return next(job for job in queue().values() if job['url'] == url)

        def watch_dom(page):
            page.bring_to_front()
            return popup.evaluate('''async () => {
                const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
                const [injected] = await chrome.scripting.executeScript({target: {tabId: tab.id}, func: () => {
                    const querySelector = Document.prototype.querySelectorAll;
                    globalThis.fixtureDOMReads = 0;
                    Document.prototype.querySelectorAll = function (selector) {
                        if (selector === 'main, article') globalThis.fixtureDOMReads++;
                        return querySelector.call(this, selector);
                    };
                }});
                return {tabId: tab.id, documentIds: [injected.documentId]};
            }''')

        def dom_reads(target):
            return popup.evaluate('''async target => {
                const [read] = await chrome.scripting.executeScript({target, func: () => globalThis.fixtureDOMReads});
                return read.result;
            }''', target)

        def advance_past(expires):
            control['clock_offset'] += max(0, expires + 1 - clock())

        page = context.new_page()
        page.goto(guide_base + 'manual-one')
        watched = watch_dom(page)
        # Offline: a real scripting API reads URL metadata only, never the region.
        expect_state('clip', 'intent')
        job = saved_job(page.url)
        assert job['state'] == 'intent' and 'data' not in job
        assert dom_reads(watched) == 0
        thread = threading.Thread(target=server_thread, daemon=True); thread.start()
        assert ready.wait(5)
        cdp = context.browser.new_browser_cdp_session()

        def extension_targets():
            return {target['targetId'] for target in cdp.send('Target.getTargets')['targetInfos']
                    if target['type'] == 'service_worker' and target['url'] == worker_url}

        def stop_extension_worker():
            target, = extension_targets()
            assert cdp.send('Target.closeTarget', {'targetId': target})['success']
            wait_for(lambda: not extension_targets(), 'extension service-worker target did not terminate')

        def drop_clip_result(when):
            control['drop_result'] = when
            start = len(results)
            expect_state('clip', 'ready')
            job = saved_job(page.url)
            assert job['state'] == 'ready'
            assert len(results) == start + 1 and control['drop_result'] is None
            assert results[start]['request'] == {'reservation': job['reservation'], 'data': job['data']}
            return job, start

        # Committed results replay the same ACK even after the saved lease expires.
        job, start = drop_clip_result('after')
        reservation = job['reservation']
        ack = {'ack': reservation['id'], 'record_id': reservation['record_id']}
        assert results[start]['response'] == (200, ack)
        assert 'never-store' not in json.dumps(queue())
        assert job['data']['excerpt'] == REPLAY['excerpt']
        check_clean(REPLAY, queue(), results[start])
        with closing(Store(state, readonly=True)) as store:
            check_evidence(store, reservation, REPLAY)
        assert stats() == (1, 1)
        assert observed_reservations(reservation['record_id']) == [reservation['id']]
        stop_extension_worker()
        advance_past(reservation['expires'])
        expect_state('resume', 'resumed')
        assert results[start + 1:] == [results[start]]
        assert job['clip_id'] not in queue()
        assert dom_reads(watched) == 1 and stats() == (1, 1)
        assert observed_reservations(reservation['record_id']) == [reservation['id']]

        denied = context.new_page()
        denied.goto('https://fixture.instagr.am/guides/manual-one')
        denied.bring_to_front()
        subprocess.run(['xdotool', 'key', 'ctrl+shift+y'], check=True)
        denied.wait_for_timeout(500)
        subprocess.run(['xdotool', 'key', 'Escape'], check=True)
        denied.wait_for_timeout(300)
        target = watch_dom(denied)
        before = len(posts), stats(), queue()
        assert send('clip') == {'ok': False, 'state': 'stopped'}
        assert (len(posts), stats(), queue()) == before
        assert dom_reads(target) == 0 and not reservations_for(denied.url)
        with closing(Store(state, readonly=True)) as store:
            assert not store.db.execute('SELECT 1 FROM records WHERE url=?', (denied.url,)).fetchone()
        denied.close()

        # When the request is lost before acceptance, the expired replay is final.
        page.goto(guide_base + 'expired')
        watched = watch_dom(page)
        before = stats()
        job, start = drop_clip_result('before')
        reservation = job['reservation']
        assert results[start]['response'] is None
        stop_extension_worker()
        advance_past(reservation['expires'])
        expect_state('resume', 'resumed')
        assert results[start + 1:] == [{'request': results[start]['request'],
                                        'response': (409, {'reason': 'lease_expired_or_revoked'})}]
        assert job['clip_id'] not in queue()
        expect_state('resume', 'resumed')
        assert len(results) == start + 2
        assert observed_reservations(reservation['record_id']) == []
        assert dom_reads(watched) == 1 and stats() == (before[0] + 1, before[1])

        # A second tab can clip the same URL once the old reservation has drained.
        page.goto(guide_base + 'superseded')
        watched = watch_dom(page)
        before = stats()
        job, start = drop_clip_result('before')
        older = job['reservation']
        assert results[start]['response'] is None
        stop_extension_worker()
        advance_past(older['expires'])
        deadline = time.monotonic() + 5
        while reservations_for(page.url)[0]['state'] != 'drained' and time.monotonic() < deadline:
            popup.wait_for_timeout(100)
        assert reservations_for(page.url)[0]['state'] == 'drained'
        second = context.new_page()
        second.goto(page.url)
        watched_second = watch_dom(second)
        expect_state('clip', 'acked')
        previous, newer = reservations_for(second.url)
        assert previous['id'] == older['id']
        assert newer['record_id'] == older['record_id'] and newer['generation'] > older['generation']
        assert newer['clip_id'] not in queue()
        assert results[start + 1]['request']['reservation']['id'] == newer['id']
        assert results[start + 1]['response'] == (200, {'ack': newer['id'], 'record_id': older['record_id']})
        expect_state('resume', 'resumed')
        assert results[start + 2:] == [{'request': results[start]['request'],
                                        'response': (409, {'reason': 'stale_generation'})}]
        assert job['clip_id'] not in queue()
        assert dom_reads(watched) == dom_reads(watched_second) == 1
        assert stats() == (before[0] + 2, before[1] + 1)
        assert observed_reservations(older['record_id']) == [newer['id']]
        second.close()

        # Lost begin leaves the uncertain checkpoint and no extraction after restart.
        page.goto(guide_base + 'manual-two')
        watched = watch_dom(page)
        before = stats()
        start = len(results)
        control['drop_begin'] = True
        expect_state('clip', 'uncertain')
        job = saved_job(page.url)
        assert job['state'] == 'uncertain' and 'data' not in job
        assert dom_reads(watched) == 0
        stop_extension_worker()
        expect_state('resume', 'resumed')
        assert queue() == {job['clip_id']: job}
        assert len(results) == start and dom_reads(watched) == 0
        assert stats() == (before[0] + 1, before[1])
        assert observed_reservations(job['reservation']['record_id']) == []
        # Chrome consent can be registered for an origin with only guide access.
        approved = popup.evaluate("origin => chrome.runtime.sendMessage({action:'approve',origin})", source_origin)
        assert approved['ok']
        grant_marker = 'key => chrome.storage.local.get(key).then(o => o[key])'
        assert popup.evaluate(grant_marker, grant_key) is True
        page.goto(guide_base + 'public'); page.bring_to_front()
        before = stats()
        submitted = send('submit')
        assert submitted['ok']
        assert run_once()
        assert stats() == (before[0] + 1, before[1] + 1)
        for index, case in enumerate(BROWSER_CASES):
            page.goto(guide_base + 'minimal/' + str(index))
            page.bring_to_front()
            before = stats()
            watched = watch_dom(page)
            with closing(Store(state, readonly=True)) as store:
                urls = {row[0] for row in store.db.execute('SELECT url FROM records')}
            start = len(posts)
            accepted = 'reason' not in case
            assert send('clip') == {'ok': True, 'state': 'acked' if accepted else 'uncertain'}, case['name']
            reservation, = reservations_for(page.url)
            assert dom_reads(watched) == 1, case['name']
            requests = [(path, body) for path, body in posts[start:] if path != '/consent']
            assert [path for path, _ in requests] == ['/reserve', '/begin'] + (['/result'] if accepted else []), case['name']
            jobs = queue()
            check_clean(case, jobs, requests)
            if accepted:
                assert reservation['clip_id'] not in jobs, case['name']
                data = requests[-1][1]['data']
                assert ' '.join(data['excerpt'].split()) == case['excerpt'], case['name']
                assert data == dict(title=case['title'], excerpt=data['excerpt'], locator=case['locator'],
                                    facts=[], published_at=None, document_key=reservation['document_id'],
                                    final_url=page.url), case['name']
            else:
                job = jobs[reservation['clip_id']]
                assert job['state'] == 'uncertain' and 'data' not in job, case['name']
            assert all(j['state'] not in ('acked', 'expired') for j in jobs.values())
            assert stats() == (before[0] + 1, before[1] + int(accepted)), case['name']
            assert reservation['state'] == ('drained' if accepted else 'running'), case['name']
            with closing(Store(state, readonly=True)) as store:
                check_evidence(store, reservation, case)
                assert {row[0] for row in store.db.execute('SELECT url FROM records')} == urls | {page.url}
                assert store.db.execute('SELECT count(*) FROM archives').fetchone()[0] == 0
            # Extraction failures are ambiguous jobs until explicit resumption revokes
            # them. Drain before trying the next document on this same origin.
            if not accepted:
                expect_state('resume', 'resumed')
        print('shared real clipper fixtures after reservation/begin: acceptance, sanitized evidence and rejection OK')

        permission = 'pattern => chrome.permissions.contains({origins:[pattern]})'
        for trigger in ('alarm', 'startup'):
            stop_extension_worker()
            page.goto(guide_base + 'manual-' + trigger)
            watched = watch_dom(page)
            before = stats()
            job, start = drop_clip_result('after')
            reservation = job['reservation']
            assert results[start]['response'] == (200, {'ack': reservation['id'], 'record_id': reservation['record_id']})
            assert dom_reads(watched) == 1
            committed = (before[0] + 1, before[1] + 1)
            assert stats() == committed

            guide_url = guide_base + 'unattended-' + trigger
            guide = context.new_page()
            guide.goto(guide_url)
            guide.bring_to_front()
            submit_start = len(posts)
            assert send('submit')['ok']
            wait_for(lambda: any(path == '/consent' for path, _ in posts[submit_start:]),
                     'explicit submit did not start consent polling')
            guide.close()

            if trigger == 'alarm':
                targets = extension_targets()
                popup.click('#alarms')
                popup.wait_for_function("document.querySelector('#status').textContent === '저장된 자료만 자동 재전송합니다.'")
                live = next(w for w in context.service_workers if w.url == worker_url)
                wait_for(lambda: live.evaluate('chrome.alarms?.onAlarm.hasListeners()'),
                         'alarm grant did not register a listener on the running worker')
                assert extension_targets() == targets
                alarm = popup.evaluate('''async () => {
                    await chrome.alarms.clearAll();
                    await chrome.alarms.create('deliver', {when: Date.now() + 4000});
                    return chrome.alarms.get('deliver');
                }''')
                assert 'periodInMinutes' not in alarm
                stop_extension_worker()
                assert time.time() * 1000 < alarm['scheduledTime'], 'alarm fired before the worker terminated'
                wake_start = len(posts)
            else:
                assert popup.evaluate('async () => { await chrome.alarms.clearAll(); return chrome.alarms.getAll(); }') == []
                page.close()
                stop_extension_worker()
                wake_start = len(posts)
                popup.close()
                context.close()
                context = launch_browser()
                cdp = context.browser.new_browser_cdp_session()

            wait_for(lambda: len(results) > start + 1 and results[start + 1]['response'],
                     f'{trigger} did not replay the saved clip')
            if trigger == 'startup':
                popup = context.new_page()
                popup.goto(extension_origin + '/popup.html')
            popup.wait_for_function('''async id => {
                const {jobs} = await chrome.storage.local.get('jobs');
                return !jobs || !Object.hasOwn(jobs, id);
            }''', arg=job['clip_id'], timeout=5000)
            assert results[start + 1:] == [results[start]]
            assert observed_reservations(reservation['record_id']) == [reservation['id']]
            if trigger == 'alarm':
                assert dom_reads(watched) == 1
            assert popup.evaluate(permission, source_origin + '/*')
            assert popup.evaluate(grant_marker, grant_key) is True

            with ThreadPoolExecutor(max_workers=1) as pool, closing(Store(state, readonly=True)) as store:
                negative = pool.submit(run_once)

                def pending_challenge():
                    assert not negative.done(), f'{trigger} collection exited before the consent challenge was observed'
                    return store.db.execute('''SELECT id, expires FROM consent_checks
                        WHERE extension_origin=? AND origin=? AND allowed IS NULL AND expires>?''',
                        (extension_origin, source_origin, clock())).fetchone()

                challenge = wait_for(pending_challenge, f'{trigger} did not reach the consent gate')
                advance_past(challenge['expires'])
                assert not negative.result(timeout=10), f'{trigger} unexpectedly authorized collection'
            assert [path for path, _ in posts[wake_start:]] == ['/result'], f'{trigger} sent other requests'
            assert stats() == committed, f'{trigger} consumed another body attempt or observation'
            pending = read_record(guide_url)
            assert pending['recheck_requested'] and pending['collected_at'] is None

            resume_start = len(posts)
            expect_state('resume', 'resumed')
            assert run_once(), f'explicit resume did not enable collection after {trigger}'
            answered = {answer['id'] for path, body in posts[resume_start:] if path == '/consent'
                        for answer in body['answers'] if answer['allowed']}
            assert answered and challenge['id'] not in answered
            collected = read_record(guide_url)
            assert collected['collected_at'] and not collected['recheck_requested']
            assert stats() == (committed[0] + 1, committed[1] + 1)

        page = context.new_page()
        paused_url = guide_base + 'unattended-paused'
        page.goto(paused_url)
        page.bring_to_front()
        assert send('submit')['ok']
        policy = next(p for p in cfg['policies'] if p['origin'] == source_origin)
        cfg['policies'].remove(policy)
        assert popup.evaluate('pattern => chrome.permissions.remove({origins:[pattern]})', source_origin + '/*')
        deadline = time.monotonic() + 10
        while popup.evaluate(grant_marker, grant_key) and time.monotonic() < deadline:
            popup.wait_for_timeout(100)
        assert popup.evaluate(grant_marker, grant_key) is None, 'worker did not acknowledge withdrawal'
        assert not popup.evaluate('pattern => chrome.permissions.contains({origins:[pattern]})', source_origin + '/*')
        denied = send('submit')
        assert not denied['ok']
        store = Store(state, readonly=True)
        try:
            assert store.db.execute('SELECT enabled FROM grants WHERE origin=? AND extension_origin=?',
                                    (source_origin, extension_origin)).fetchone()[0] == 0
            paused = json.loads(store.db.execute('SELECT data FROM records WHERE url=?', (paused_url,)).fetchone()[0])
            assert paused['recheck_requested'] and paused['collected_at'] is None
        finally: store.close()
        before = stats()
        cfg['policies'].append(policy)
        assert not run_once(), 'restored source approval must not restore withdrawn Chrome consent'
        assert stats() == before, 'withdrawn consent must not reserve a body slot or collect the queued URL'
        context.close()
        control['stop'] = True; thread.join(timeout=5)
    print('real Chrome extension: delivery-only alarm and startup, ACK replay, expiry, supersession, begin loss, explicit consent and withdrawal OK')


if __name__ == '__main__': run(sys.argv[1], sys.argv[2])
